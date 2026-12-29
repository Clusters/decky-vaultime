#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Clusters
#
# DEV TOOL — never ships inside the plugin. Test suite for status_client.py
# (the backend status client + poller, Piece 3). Runs the real dev mock
# (dev/mock_vaultime.py) on /tmp sockets end-to-end, plus inline fake
# asyncio servers for the wire behaviour the mock cannot produce.
#
# Run:  python3 dev/test_status_client.py
# Exit code 0 = every test PASS, non-zero = at least one FAIL.
# Stdlib unittest only — no pytest, no pip.

import asyncio
import json
import os
import shutil
import signal
import sys
import tempfile
import time
import unittest
from unittest import mock as unittest_mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
MOCK_PATH = os.path.join(HERE, "mock_vaultime.py")
for _p in (HERE, ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from status_client import (  # noqa: E402
    MAX_RESPONSE_LINE_BYTES,
    GameStatus,
    StatusOutcome,
    StatusPoller,
    VaultimeStatus,
    default_socket_path,
    request_status,
)
from mock_vaultime import FIXTURES, MOCK_VERSION, RECENT_DAYS  # noqa: E402

# The standard request, spelled out independently of status_client so the
# wire test checks the module against the contract, not against itself.
EXPECTED_JSON = json.dumps({"v": 1, "ask": "status"}).encode()  # 25 bytes
EXPECTED_WIRE = EXPECTED_JSON + b"\n"  # 26 bytes on the wire


# ------------------------------------------------------- mock management ---


async def spawn_mock(root, *args):
    """Start dev/mock_vaultime.py on <root>/run/game-mode.sock and wait
    until the socket file exists. Returns (proc, sock_path)."""
    sock = os.path.join(root, "run", "game-mode.sock")
    proc = await asyncio.create_subprocess_exec(
        sys.executable, MOCK_PATH, "--socket", sock, *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    deadline = time.monotonic() + 10
    while not os.path.lexists(sock):
        if proc.returncode is not None:
            err = (await proc.stderr.read()).decode(errors="replace")
            raise RuntimeError(f"mock exited during start: {err}")
        if time.monotonic() > deadline:
            proc.kill()
            raise RuntimeError("mock did not create the socket within 10 s")
        await asyncio.sleep(0.02)
    return proc, sock


async def stop_mock(proc):
    """SIGINT the mock like Ctrl-C; kill it if it does not exit in time."""
    if proc.returncode is None:
        try:
            proc.send_signal(signal.SIGINT)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()


def valid_answer_line(**overrides):
    """One compact, well-formed status answer line (idle fixture)."""
    status = {
        "version": MOCK_VERSION,
        "running": [],
        "played_today_ms": 0,
        "played_recent_ms": 0,
        "recent_days": RECENT_DAYS,
        "key_waits": False,
    }
    status.update(overrides)
    return json.dumps({"v": 1, "status": status}, separators=(",", ":")).encode() + b"\n"


def canned_handler(line):
    """A server that reads the request, then writes exactly `line` and
    closes — for answers the real mock cannot produce."""

    async def handler(reader, writer):
        try:
            await asyncio.wait_for(reader.readuntil(b"\n"), timeout=5)
            writer.write(line)
            await writer.drain()
        except (asyncio.TimeoutError, OSError, asyncio.LimitOverrunError):
            pass
        finally:
            try:
                writer.close()
            except OSError:
                pass

    return handler


# ------------------------------------------------------------------ tests ---


class StatusClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._root = tempfile.mkdtemp(prefix="vaultime-status-test-")

    def tearDown(self):
        shutil.rmtree(self._root, ignore_errors=True)

    def _subdir(self, name="case-"):
        return tempfile.mkdtemp(prefix=name, dir=self._root)

    async def _wait_until(self, predicate, timeout_s, context):
        """Poll `predicate` until true; fail with `context` on timeout."""
        deadline = time.monotonic() + timeout_s
        while not predicate():
            if time.monotonic() > deadline:
                self.fail(f"timed out after {timeout_s:g} s; {context}")
            await asyncio.sleep(0.05)

    # -- end-to-end against the real mock ---------------------------------

    async def test_all_fixtures_end_to_end(self):
        """Every mock fixture, through request_status: OK, and every model
        field matches the fixture (plus hidden_game's null title and
        key_waits' True)."""
        for name, fixture in FIXTURES.items():
            with self.subTest(fixture=name):
                root = self._subdir(name + "-")
                proc, sock = await spawn_mock(root, "--fixture", name)
                try:
                    result = await request_status(sock, timeout_s=5.0)
                finally:
                    await stop_mock(proc)
                self.assertIs(result.outcome, StatusOutcome.OK, result.detail)
                expected = VaultimeStatus(
                    version=MOCK_VERSION,
                    running=[
                        GameStatus(g["title"], g["runtime_ms"], g["active_ms"], g["idle_ms"])
                        for g in fixture["running"]
                    ],
                    played_today_ms=fixture["played_today_ms"],
                    played_recent_ms=fixture["played_recent_ms"],
                    recent_days=RECENT_DAYS,
                    key_waits=fixture["key_waits"],
                )
                self.assertEqual(result.status, expected)

    async def test_hidden_game_title_is_none(self):
        root = self._subdir("hidden-")
        proc, sock = await spawn_mock(root, "--fixture", "hidden_game")
        try:
            result = await request_status(sock, timeout_s=5.0)
        finally:
            await stop_mock(proc)
        self.assertIs(result.outcome, StatusOutcome.OK, result.detail)
        self.assertEqual(len(result.status.running), 1)
        self.assertIsNone(result.status.running[0].title)

    async def test_key_waits_fixture(self):
        root = self._subdir("kw-")
        proc, sock = await spawn_mock(root, "--fixture", "key_waits")
        try:
            result = await request_status(sock, timeout_s=5.0)
        finally:
            await stop_mock(proc)
        self.assertIs(result.outcome, StatusOutcome.OK, result.detail)
        self.assertTrue(result.status.key_waits)

    async def test_request_bytes_on_wire(self):
        """The inline server records EXACTLY what it received: the 25-byte
        JSON request (+\\n = 26 on the wire, inside the 35-byte limit) and
        nothing else, ever."""
        root = self._subdir("wire-")
        sock = os.path.join(root, "wire.sock")
        received = bytearray()
        handler_done = asyncio.Event()
        extra_from_client = None

        async def handler(reader, writer):
            nonlocal extra_from_client
            try:
                line = await asyncio.wait_for(reader.readuntil(b"\n"), timeout=5)
                received.extend(line)
                writer.write(valid_answer_line())
                await writer.drain()
                # Anything else the client sends would show up here; a
                # well-behaved client closes after the answer instead.
                extra_from_client = await asyncio.wait_for(reader.read(64), timeout=2)
            except (asyncio.TimeoutError, OSError, asyncio.LimitOverrunError):
                extra_from_client = b"<handler error>"
            finally:
                try:
                    writer.close()
                except OSError:
                    pass
                handler_done.set()

        server = await asyncio.start_unix_server(handler, path=sock)
        try:
            result = await request_status(sock, timeout_s=5.0)
        finally:
            server.close()
            await server.wait_closed()

        self.assertIs(result.outcome, StatusOutcome.OK, result.detail)
        self.assertEqual(bytes(received), EXPECTED_WIRE)
        self.assertEqual(len(EXPECTED_JSON), 25)  # the JSON body itself
        self.assertEqual(len(EXPECTED_WIRE), 26)  # + "\n", inside the 35 limit
        self.assertLessEqual(len(received), 35)
        await asyncio.wait_for(handler_done.wait(), timeout=3)
        self.assertEqual(extra_from_client, b"")  # client sent nothing else

    async def test_connect_error_missing_socket(self):
        root = self._subdir("missing-")
        result = await request_status(os.path.join(root, "nope.sock"), timeout_s=2.0)
        self.assertIs(result.outcome, StatusOutcome.CONNECT_ERROR)
        self.assertTrue(result.detail)

    async def test_connect_error_not_a_socket(self):
        root = self._subdir("notasock-")
        path = os.path.join(root, "regular-file")
        with open(path, "wb"):
            pass
        result = await request_status(path, timeout_s=2.0)
        self.assertIs(result.outcome, StatusOutcome.CONNECT_ERROR)
        self.assertTrue(result.detail)

    # -- inline fake servers: outcomes the mock cannot produce --------------

    async def _one_connection_case(self, line, expected_outcome, label):
        root = self._subdir("fake-")
        sock = os.path.join(root, "s.sock")
        server = await asyncio.start_unix_server(canned_handler(line), path=sock)
        try:
            result = await request_status(sock, timeout_s=3.0)
        finally:
            server.close()
            await server.wait_closed()
        self.assertIs(result.outcome, expected_outcome, f"{label}: {result.detail}")

    async def test_oversized_answer_line_fails_closed(self):
        # A same-user peer streaming an unbounded line must not grow
        # memory: over MAX_RESPONSE_LINE_BYTES -> BAD_DATA, no parse.
        await self._one_connection_case(
            b"x" * (MAX_RESPONSE_LINE_BYTES + 1) + b"\n",
            StatusOutcome.BAD_DATA,
            "exceeded",
        )

    async def test_protocol_null(self):
        await self._one_connection_case(
            b'{"v":1,"status":null}\n', StatusOutcome.PROTOCOL_NULL, "status=null"
        )

    async def test_bad_data_answers(self):
        cases = [
            ("not JSON", b"this is not json\n"),
            ("truncated JSON", b'{"v":1,"status":{"version":' + b"\n"),
            ("JSON non-object", b"[1, 2]\n"),
            ("no status key", b'{"v":1}\n'),
            ("status not an object", b'{"v":1,"status":[]}\n'),
            ("version wrong type", valid_answer_line(version=1)),
            ("runtime_ms wrong type", valid_answer_line(
                running=[{"title": "X", "runtime_ms": "3725000", "active_ms": 1, "idle_ms": 1}])),
            ("runtime_ms is a bool", valid_answer_line(
                running=[{"title": "X", "runtime_ms": True, "active_ms": 1, "idle_ms": 1}])),
            ("title wrong type", valid_answer_line(
                running=[{"title": 42, "runtime_ms": 1, "active_ms": 1, "idle_ms": 1}])),
            ("key_waits wrong type", valid_answer_line(key_waits="no")),
            ("recent_days missing",
                b'{"v":1,"status":{"version":"0.9.0","running":[],'
                b'"played_today_ms":0,"played_recent_ms":0,"key_waits":false}}\n'),
        ]
        for label, line in cases:
            with self.subTest(case=label):
                await self._one_connection_case(line, StatusOutcome.BAD_DATA, label)

    async def test_partial_line_is_no_answer(self):
        # A truncated answer (no "\n", then EOF) is a partial line, not
        # BAD_DATA: the peer closed mid-answer.
        await self._one_connection_case(b'{"v":1,"st', StatusOutcome.NO_ANSWER, "partial")

    async def test_never_answering_times_out_and_client_closes(self):
        """The DB-busy shape: connection accepted, request read, then
        silence. The client must TIMEOUT — and close its connection
        (no half-open connection left behind)."""
        root = self._subdir("silent-")
        sock = os.path.join(root, "s.sock")
        request_seen = asyncio.Event()
        client_gone = asyncio.Event()

        async def handler(reader, writer):
            try:
                await asyncio.wait_for(reader.readuntil(b"\n"), timeout=5)
                request_seen.set()
                data = await reader.read(64)  # b"" once the client closes
                if not data:
                    client_gone.set()
            except (asyncio.TimeoutError, OSError):
                pass
            finally:
                try:
                    writer.close()
                except OSError:
                    pass

        server = await asyncio.start_unix_server(handler, path=sock)
        try:
            t0 = time.monotonic()
            result = await request_status(sock, timeout_s=0.3)
            dt = time.monotonic() - t0
            self.assertIs(result.outcome, StatusOutcome.TIMEOUT, result.detail)
            self.assertGreaterEqual(dt, 0.25)
            # The timed-out client must close its connection.
            await asyncio.wait_for(client_gone.wait(), timeout=3)
        finally:
            server.close()
            await server.wait_closed()

    async def test_close_immediately_is_no_answer(self):
        root = self._subdir("close-")
        sock = os.path.join(root, "s.sock")

        async def handler(reader, writer):
            try:
                writer.close()
            except OSError:
                pass

        server = await asyncio.start_unix_server(handler, path=sock)
        try:
            result = await request_status(sock, timeout_s=3.0)
        finally:
            server.close()
            await server.wait_closed()
        self.assertIs(result.outcome, StatusOutcome.NO_ANSWER, result.detail)

    async def test_extra_keys_tolerated(self):
        """Unknown extra keys in status (and in a running entry) are
        tolerated; the known fields still validate."""
        line = (
            b'{"v":1,"status":{"version":"0.9.0","running":['
            b'{"title":"X","runtime_ms":5,"active_ms":4,"idle_ms":1,"future":"x"}],'
            b'"played_today_ms":0,"played_recent_ms":0,"recent_days":7,'
            b'"key_waits":false,"future_field":42}}\n'
        )
        root = self._subdir("extra-")
        sock = os.path.join(root, "s.sock")
        server = await asyncio.start_unix_server(canned_handler(line), path=sock)
        try:
            result = await request_status(sock, timeout_s=3.0)
        finally:
            server.close()
            await server.wait_closed()
        self.assertIs(result.outcome, StatusOutcome.OK, result.detail)
        self.assertEqual(
            result.status,
            VaultimeStatus(
                version="0.9.0",
                running=[GameStatus(title="X", runtime_ms=5, active_ms=4, idle_ms=1)],
                played_today_ms=0,
                played_recent_ms=0,
                recent_days=7,
                key_waits=False,
            ),
        )

    # -- default_socket_path ------------------------------------------------

    def test_default_socket_path(self):
        expected_tail = os.path.join("vaultime", "game-mode.sock")
        with unittest_mock.patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": "/run/user/4242"}, clear=True
        ):
            self.assertEqual(default_socket_path(), "/run/user/4242/" + expected_tail)
        # Decky backends get no XDG_RUNTIME_DIR: fall back to /run/user/<uid>.
        with unittest_mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                default_socket_path(), f"/run/user/{os.getuid()}/" + expected_tail
            )
        with unittest_mock.patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": ""}, clear=True
        ):
            self.assertEqual(
                default_socket_path(), f"/run/user/{os.getuid()}/" + expected_tail
            )

    # -- StatusPoller --------------------------------------------------------

    async def test_poller_busy_window_recovers(self):
        """--busy 3: the poller goes to a non-OK outcome (no crash), keeps
        polling, and recovers to OK after the window."""
        root = self._subdir("busy-")
        proc, sock = await spawn_mock(root, "--busy", "3")
        outcomes = []
        poller = StatusPoller(
            sock, interval_s=0.5, timeout_s=1.0, on_outcome=outcomes.append
        )
        try:
            await poller.start()
            await self._wait_until(
                lambda: poller.last_result is not None
                and poller.last_result.outcome is StatusOutcome.OK,
                10,
                f"outcomes so far: {[r.outcome.value for r in outcomes]}",
            )
            self.assertTrue(poller.running, "poller stopped (crashed?)")
            first_ok = next(
                i for i, r in enumerate(outcomes) if r.outcome is StatusOutcome.OK
            )
            self.assertGreater(first_ok, 0, "recovered without ever failing")
            self.assertTrue(
                all(r.outcome is not StatusOutcome.OK for r in outcomes[:first_ok])
            )
            self.assertIsNotNone(poller.last_status)
            self.assertEqual(poller.consecutive_failures, 0)
        finally:
            await poller.stop()
            await stop_mock(proc)

    async def test_poller_kill_restart_and_last_good_survives(self):
        """Kill the mock mid-test -> CONNECT_ERROR streak, last good status
        survives, the poller keeps trying; restart -> back to OK."""
        root = self._subdir("kill-")
        proc, sock = await spawn_mock(root, "--fixture", "one_game")
        outcomes = []
        poller = StatusPoller(
            sock, interval_s=0.5, timeout_s=1.0, on_outcome=outcomes.append
        )
        try:
            await poller.start()
            await self._wait_until(
                lambda: poller.last_status is not None
                and poller.last_result.outcome is StatusOutcome.OK,
                10,
                f"outcomes so far: {[r.outcome.value for r in outcomes]}",
            )
            good = poller.last_status
            self.assertEqual([g.title for g in good.running], ["Celeste"])

            # Kill the mock mid-test.
            proc.kill()
            await proc.wait()

            await self._wait_until(
                lambda: poller.consecutive_failures >= 2,
                10,
                f"outcomes so far: {[r.outcome.value for r in outcomes]}",
            )
            self.assertIs(poller.last_result.outcome, StatusOutcome.CONNECT_ERROR)
            self.assertEqual(poller.last_status, good)  # last good survives
            self.assertTrue(poller.running, "poller gave up instead of retrying")

            # Restart on the same socket path, different fixture.
            proc2, sock2 = await spawn_mock(root, "--fixture", "two_games")
            self.assertEqual(sock2, sock)
            try:
                await self._wait_until(
                    lambda: poller.last_result.outcome is StatusOutcome.OK
                    and poller.last_status != good,
                    10,
                    f"outcomes so far: {[r.outcome.value for r in outcomes]}",
                )
                self.assertEqual(
                    [g.title for g in poller.last_status.running], ["Celeste", "Hades"]
                )
            finally:
                await stop_mock(proc2)
        finally:
            await poller.stop()
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    async def test_poller_stop_while_in_flight(self):
        """stop() during an in-flight request returns promptly, raises
        nothing, leaves no orphan task, and closes the connection."""
        root = self._subdir("inflight-")
        sock = os.path.join(root, "s.sock")
        request_seen = asyncio.Event()
        client_gone = asyncio.Event()

        async def handler(reader, writer):
            try:
                await asyncio.wait_for(reader.readuntil(b"\n"), timeout=5)
                request_seen.set()
                data = await reader.read(64)  # b"" once the client closes
                if not data:
                    client_gone.set()
            except (asyncio.TimeoutError, OSError):
                pass
            finally:
                try:
                    writer.close()
                except OSError:
                    pass

        server = await asyncio.start_unix_server(handler, path=sock)
        poller = StatusPoller(sock, interval_s=0.2, timeout_s=5.0)
        try:
            await poller.start()
            await asyncio.wait_for(request_seen.wait(), timeout=5)
            t0 = time.monotonic()
            await poller.stop()
            dt = time.monotonic() - t0
            self.assertLess(dt, 1.0, f"stop() took {dt:.2f} s")
            self.assertFalse(poller.running)
            self.assertIsNone(poller.last_result)  # the tick never completed
            self.assertIsNone(poller.last_status)
            # The in-flight connection was closed, not left half-open.
            await asyncio.wait_for(client_gone.wait(), timeout=3)
            # No orphan poll task.
            poller_tasks = [
                t for t in asyncio.all_tasks()
                if t.get_name() == "vaultime-status-poller"
            ]
            self.assertEqual(poller_tasks, [])
            # Stopping again is a no-op.
            await poller.stop()
        finally:
            server.close()
            await server.wait_closed()
            await poller.stop()

    async def test_poller_stop_without_start(self):
        poller = StatusPoller(os.path.join(self._root, "never.sock"))
        await poller.stop()  # no-op, must not raise
        self.assertFalse(poller.running)
        self.assertIsNone(poller.last_status)
        self.assertIsNone(poller.last_result)
        self.assertEqual(poller.consecutive_failures, 0)

    async def test_poller_callback_exception_does_not_kill_loop(self):
        """A misbehaving on_update must not stop the polling."""
        root = self._subdir("cb-")
        proc, sock = await spawn_mock(root, "--fixture", "idle")
        calls = []

        def bad_update(_model):
            calls.append(1)
            raise RuntimeError("boom")

        poller = StatusPoller(sock, interval_s=0.3, timeout_s=2.0, on_update=bad_update)
        try:
            await poller.start()
            await self._wait_until(lambda: len(calls) >= 2, 8, f"calls: {len(calls)}")
            self.assertTrue(poller.running)
        finally:
            await poller.stop()
            await stop_mock(proc)


if __name__ == "__main__":
    unittest.main(verbosity=2)