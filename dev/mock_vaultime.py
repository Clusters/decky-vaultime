#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Clusters
#
# DEV TOOL — never ships inside the plugin. Dev-only mock of Vaultime's
# Game Mode status socket, for testing the backend status client/poller
# (Piece 3) and the QAM panels (Pieces 8-10) on a Linux machine with no
# Deck and no Vaultime binary. See dev/mock_smoke.py for the self-test.

"""Mock of Vaultime's Game Mode status socket.

Vaultime 0.9 answers on a Unix socket at
``$XDG_RUNTIME_DIR/vaultime/game-mode.sock``. Send one JSON line, read one
back (the whole contract: https://vaultime.org/docs/game-mode-plugins/):

    request:  {"v": 1, "ask": "status"}
    answer:   {"v":1,"status":{"version":"0.9.0","running":[...],
              "played_today_ms":N,"played_recent_ms":N,"recent_days":7,
              "key_waits":false}}

Protocol fidelity (mirrored from the contract):

- One JSON line per connection, terminated by ``\\n``.
- The request line takes at most 35 bytes INCLUDING the line end; a longer
  line closes the connection without an answer.
- A connection that has not sent its whole line within 2 seconds closes
  without an answer.
- ``v == 1`` AND ``ask == "status"`` gets the status answer; a well-formed
  request with another ``v`` or ``ask`` gets ``{"v":1,"status":null}``.
- Answers go out one connection after the other: the whole exchange of a
  connection is served under one lock, so a client mid-line never
  interleaves with another.
- The socket is read-only: the only ask is "status" and nothing here can
  change state through a connection.
- Vaultime closes every connection whose peer the kernel names as another
  user; the mock does the same (SO_PEERCRED).

Defensive choices where the contract is silent (documented, deliberate):

- Malformed JSON (or JSON that is not an object) closes the connection
  without an answer — real Vaultime's behaviour for garbage is unspecified;
  we choose the defensive close.
- Extra keys in a valid request are ignored.
- A partial line left at EOF closes without an answer.
- The 2-second line window starts when the server begins serving the
  connection (sequential serving can delay the start slightly).
- ``--busy`` holds the connection open and silent inside the lock, so a
  busy window stalls every connection, like a busy database would.
"""

import argparse
import asyncio
import json
import os
import signal
import socket
import stat
import struct
import sys
import time

MOCK_VERSION = "0.9.0-mock"
RECENT_DAYS = 7

LINE_LIMIT_BYTES = 35  # request line, including the "\n"
READ_TIMEOUT_S = 2.0   # max wait for a whole line after the connect

# Fixed order for --sequence cycling.
SEQUENCE_ORDER = ("idle", "one_game", "two_games", "hidden_game", "key_waits")

# In --sequence mode the played_* values advance once per cycle, so a
# poller can observe them changing across cycles.
SEQUENCE_TODAY_STEP_MS = 300_000
SEQUENCE_RECENT_STEP_MS = 120_000

DEFAULT_INTERVAL_S = 5.0

# The fixtures. played_today_ms / played_recent_ms differ per fixture; in
# --sequence mode they additionally advance per cycle (see above).
#
# two_games note: two installs of one game running at the same time show as
# ONE running entry with the times of the session that started first (the
# contract's dedup rule). That case is NOT modelled as a separate fixture —
# on the wire it is indistinguishable from an ordinary single-game entry,
# and Vaultime works the number out before it ever reaches the socket.
FIXTURES = {
    "idle": {
        "running": [],
        "played_today_ms": 0,
        "played_recent_ms": 0,
        "key_waits": False,
    },
    "one_game": {
        "running": [
            {"title": "Celeste", "runtime_ms": 3725000, "active_ms": 3400000, "idle_ms": 325000},
        ],
        "played_today_ms": 5400000,
        "played_recent_ms": 61200000,
        "key_waits": False,
    },
    "two_games": {
        # Oldest first, as the contract lists running.
        "running": [
            {"title": "Celeste", "runtime_ms": 3725000, "active_ms": 3400000, "idle_ms": 325000},
            {"title": "Hades", "runtime_ms": 2100000, "active_ms": 1950000, "idle_ms": 150000},
        ],
        "played_today_ms": 7650000,
        "played_recent_ms": 64800000,
        "key_waits": False,
    },
    "hidden_game": {
        "running": [
            {"title": None, "runtime_ms": 900000, "active_ms": 800000, "idle_ms": 100000},
        ],
        "played_today_ms": 2340000,
        "played_recent_ms": 30600000,
        "key_waits": False,
    },
    "key_waits": {
        "running": [
            {"title": "Hades", "runtime_ms": 1200000, "active_ms": 1050000, "idle_ms": 150000},
        ],
        "played_today_ms": 1080000,
        "played_recent_ms": 12600000,
        "key_waits": True,
    },
}


class MockState:
    """What the socket answers from. Read-only by construction: the only
    way in is a status request, and connections cannot change anything."""

    def __init__(self, args):
        self._start = time.monotonic()
        self._fixture = args.fixture
        self._sequence = args.sequence
        self._interval = args.interval
        self._busy_s = args.busy
        self._busy_until = self._start + args.busy

    @property
    def busy_until(self):
        return self._busy_until

    def cycles_elapsed(self):
        """How many --sequence cycles have passed; 0 without --sequence."""
        if not self._sequence:
            return 0
        return int((time.monotonic() - self._start) // self._interval)

    def current_fixture(self):
        """The fixture to answer with right now. With --sequence it cycles
        through SEQUENCE_ORDER in fixed order, starting at --fixture."""
        if not self._sequence:
            return self._fixture
        index = SEQUENCE_ORDER.index(self._fixture)
        return SEQUENCE_ORDER[(index + self.cycles_elapsed()) % len(SEQUENCE_ORDER)]

    def status(self):
        name = self.current_fixture()
        fixture = FIXTURES[name]
        cycles = self.cycles_elapsed()
        return {
            "version": MOCK_VERSION,
            "running": [dict(game) for game in fixture["running"]],
            "played_today_ms": fixture["played_today_ms"] + cycles * SEQUENCE_TODAY_STEP_MS,
            "played_recent_ms": fixture["played_recent_ms"] + cycles * SEQUENCE_RECENT_STEP_MS,
            "recent_days": RECENT_DAYS,
            "key_waits": fixture["key_waits"],
        }

    def describe(self):
        if self._sequence:
            what = (
                f"sequence {' -> '.join(SEQUENCE_ORDER)} every "
                f"{self._interval:g} s, from {self._fixture}"
            )
        else:
            what = f"fixture {self._fixture}"
        if self._busy_s > 0:
            what += f"; silent for the first {self._busy_s:g} s (--busy)"
        return what


def encode_answer(answer):
    """One compact JSON line, the way Vaultime writes its answer."""
    return json.dumps(answer, separators=(",", ":")).encode("utf-8") + b"\n"


def _peer_uid(writer):
    """The uid the kernel names for the connection's peer, or None when the
    platform/transport does not tell us (then the check is skipped)."""
    try:
        sock = writer.get_extra_info("socket")
        if sock is None:
            return None
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return struct.unpack("3i", creds)[1]
    except (AttributeError, OSError, ValueError, TypeError, struct.error):
        return None


def interpret_request(line, state):
    """Return the answer object for a request line, or None to close the
    connection without answering.

    - malformed JSON, or JSON that is not an object -> None (defensive close)
    - v == 1 (a real integer, not a bool) and ask == "status"
                                                        -> the status object
    - any other well-formed object             -> {"v":1,"status":null}
    """
    try:
        request = json.loads(line)
    except ValueError:
        return None
    if not isinstance(request, dict):
        return None
    version = request.get("v")
    ask = request.get("ask")
    if (
        isinstance(version, int)
        and not isinstance(version, bool)
        and version == 1
        and isinstance(ask, str)
        and ask == "status"
    ):
        return {"v": 1, "status": state.status()}
    return {"v": 1, "status": None}


async def _read_line(reader):
    """One whole request line, or None when the contract says to close
    without answering:

    - no whole line within READ_TIMEOUT_S of the connect -> None
    - EOF before any data, or an incomplete line at EOF  -> None
    - more than LINE_LIMIT_BYTES including the "\\n"      -> None
    """
    try:
        line = await asyncio.wait_for(reader.readline(), timeout=READ_TIMEOUT_S)
    except (asyncio.TimeoutError, asyncio.LimitOverrunError):
        return None
    if not line or not line.endswith(b"\n"):
        return None
    if len(line) > LINE_LIMIT_BYTES:
        return None
    return line


async def handle_connection(reader, writer, state, lock):
    try:
        uid = _peer_uid(writer)
        if uid is not None and uid != os.getuid():
            return  # Vaultime closes connections whose peer is another user
        async with lock:
            # Served one connection after the other: this connection's whole
            # exchange finishes before the next one starts.
            line = await _read_line(reader)
            if line is None:
                return  # close without answering
            answer = interpret_request(line, state)
            if answer is None:
                return  # close without answering
            stall = state.busy_until - time.monotonic()
            if stall > 0:
                # --busy, the DB-busy case: the connection stays open and
                # silent; the answer goes out once the window has passed.
                await asyncio.sleep(stall)
            writer.write(encode_answer(answer))
            await writer.drain()
    except (ConnectionError, OSError):
        pass  # the client went away mid-exchange
    finally:
        try:
            writer.close()
        except OSError:
            pass


def default_socket_path():
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime_dir:
        raise SystemExit("error: XDG_RUNTIME_DIR is not set; pass --socket PATH")
    return os.path.join(runtime_dir, "vaultime", "game-mode.sock")


def prepare_socket(path):
    """Create the socket's folder (0700 — the folder is the account's alone)
    and unlink a stale socket. Returns whether the mock created the folder,
    so cleanup only removes what it made."""
    parent = os.path.dirname(path) or "."
    created_dir = False
    if not os.path.isdir(parent):
        os.makedirs(parent, mode=0o700, exist_ok=True)
        os.chmod(parent, 0o700)
        created_dir = True
    if os.path.lexists(path):
        if not stat.S_ISSOCK(os.lstat(path).st_mode):
            raise SystemExit(f"error: {path} exists and is not a socket; refusing to remove it")
        os.unlink(path)  # stale socket from a mock that died hard
    return created_dir


def cleanup_socket(path, created_dir):
    """Remove the socket, and the folder too when the mock created it."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    if created_dir:
        parent = os.path.dirname(path) or "."
        try:
            os.rmdir(parent)
        except OSError as exc:
            print(f"warning: could not remove {parent}: {exc}", file=sys.stderr)


async def run(sock_path, state):
    created_dir = prepare_socket(sock_path)
    try:
        lock = asyncio.Lock()

        async def on_connection(reader, writer):
            await handle_connection(reader, writer, state, lock)

        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)

        server = await asyncio.start_unix_server(on_connection, path=sock_path)
        os.chmod(sock_path, 0o600)  # the socket is the account's alone
        print(f"mock Vaultime status socket: {sock_path} ({state.describe()})", flush=True)

        await stop.wait()
    finally:
        server.close()
        await server.wait_closed()
        cleanup_socket(sock_path, created_dir)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description=(
            "Dev-only mock of Vaultime's Game Mode status socket "
            "($XDG_RUNTIME_DIR/vaultime/game-mode.sock). Never ships with "
            "the plugin."
        ),
    )
    parser.add_argument(
        "--socket", metavar="PATH", default=None,
        help="socket path (default: $XDG_RUNTIME_DIR/vaultime/game-mode.sock)",
    )
    parser.add_argument(
        "--fixture", choices=SEQUENCE_ORDER, default="idle",
        help="fixture to answer with",
    )
    parser.add_argument(
        "--sequence", action="store_true",
        help="cycle fixtures in fixed order "
             f"({' -> '.join(SEQUENCE_ORDER)}) every --interval seconds",
    )
    parser.add_argument(
        "--interval", metavar="SECONDS", type=float, default=DEFAULT_INTERVAL_S,
        help="seconds per fixture in --sequence mode (default: %(default)s)",
    )
    parser.add_argument(
        "--busy", metavar="SECONDS", type=float, default=0.0,
        help="for this long after start, keep connections open and silent "
             "(the DB-busy case), then answer normally (default: %(default)s)",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    sock_path = args.socket or default_socket_path()
    state = MockState(args)
    try:
        asyncio.run(run(sock_path, state))
    except KeyboardInterrupt:
        pass  # a signal arrived before the handlers were installed
    return 0


if __name__ == "__main__":
    sys.exit(main())
