#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Clusters
#
# DEV TOOL — never ships inside the plugin. Self-test for dev/mock_vaultime.py:
# spawns the mock on a /tmp socket per case and checks the wire behaviour
# against the Game Mode plugin contract
# (https://vaultime.org/docs/game-mode-plugins/).
#
# Run:  python3 dev/mock_smoke.py
# Exit code 0 = every case PASS, non-zero = at least one FAIL.

import asyncio
import json
import os
import shutil
import signal
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
MOCK = os.path.join(HERE, "mock_vaultime.py")

# The standard request: json.dumps writes it with 25 bytes, +"\n" = 26,
# inside the 35-byte line limit.
REQ = json.dumps({"v": 1, "ask": "status"}).encode() + b"\n"
assert len(REQ) == 26, len(REQ)

# Expected answers, hardcoded here on purpose: the mock must be checked
# against the contract, not against its own fixture table.
EXPECTED_STATUS = {
    "idle": {
        "version": "0.9.0-mock",
        "running": [],
        "played_today_ms": 0,
        "played_recent_ms": 0,
        "recent_days": 7,
        "key_waits": False,
    },
    "one_game": {
        "version": "0.9.0-mock",
        "running": [
            {"title": "Celeste", "runtime_ms": 3725000, "active_ms": 3400000, "idle_ms": 325000},
        ],
        "played_today_ms": 5400000,
        "played_recent_ms": 61200000,
        "recent_days": 7,
        "key_waits": False,
    },
    "two_games": {
        "version": "0.9.0-mock",
        "running": [
            {"title": "Celeste", "runtime_ms": 3725000, "active_ms": 3400000, "idle_ms": 325000},
            {"title": "Hades", "runtime_ms": 2100000, "active_ms": 1950000, "idle_ms": 150000},
        ],
        "played_today_ms": 7650000,
        "played_recent_ms": 64800000,
        "recent_days": 7,
        "key_waits": False,
    },
    "hidden_game": {
        "version": "0.9.0-mock",
        "running": [
            {"title": None, "runtime_ms": 900000, "active_ms": 800000, "idle_ms": 100000},
        ],
        "played_today_ms": 2340000,
        "played_recent_ms": 30600000,
        "recent_days": 7,
        "key_waits": False,
    },
    "key_waits": {
        "version": "0.9.0-mock",
        "running": [
            {"title": "Hades", "runtime_ms": 1200000, "active_ms": 1050000, "idle_ms": 150000},
        ],
        "played_today_ms": 1080000,
        "played_recent_ms": 12600000,
        "recent_days": 7,
        "key_waits": True,
    },
}
NULL_ANSWER = {"v": 1, "status": None}


def status_answer(name):
    return {"v": 1, "status": EXPECTED_STATUS[name]}


class MockProcess:
    """The mock under test, on its own socket in its own directory under
    /tmp. stop() also checks the mock cleaned up after itself."""

    def __init__(self, root, *args):
        self.root = root
        self.sock = os.path.join(root, "run", "game-mode.sock")
        self.args = list(args)
        self.proc = None

    async def start(self):
        argv = [sys.executable, MOCK, "--socket", self.sock, *self.args]
        self.proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        deadline = time.monotonic() + 10
        while not os.path.exists(self.sock):
            if self.proc.returncode is not None:
                err = (await self.proc.stderr.read()).decode(errors="replace")
                raise RuntimeError(f"mock exited during start: {err}")
            if time.monotonic() > deadline:
                self.proc.kill()
                raise RuntimeError("mock did not create the socket within 10 s")
            await asyncio.sleep(0.02)
        return self

    async def stop(self):
        """SIGINT it like Ctrl-C; assert it exited cleanly and removed the
        socket and the folder it created."""
        if self.proc.returncode is None:
            try:
                self.proc.send_signal(signal.SIGINT)
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(self.proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            self.proc.kill()
            await self.proc.wait()
            raise RuntimeError("mock did not exit within 5 s of SIGINT; killed")
        problems = []
        if self.proc.returncode != 0:
            problems.append(f"exit code {self.proc.returncode}")
        if os.path.lexists(self.sock):
            problems.append("socket still exists")
        if os.path.isdir(os.path.dirname(self.sock)):
            problems.append("socket folder still exists (the mock created it, so it must remove it)")
        if problems:
            raise RuntimeError("; ".join(problems))

    async def ask(self, payload=REQ, read_timeout=5.0):
        """Connect, send one line, read the answer. Returns (line, tail)
        where tail must be b"" (EOF, nothing else after the one line)."""
        reader, writer = await asyncio.open_unix_connection(path=self.sock)
        try:
            writer.write(payload)
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=read_timeout)
            tail = await asyncio.wait_for(reader.read(4096), timeout=2.0)
            return line, tail
        finally:
            writer.close()

    async def expect_silent_close(self, payload, read_timeout=3.0):
        """The connection must be closed with no bytes back."""
        reader, writer = await asyncio.open_unix_connection(path=self.sock)
        try:
            writer.write(payload)
            await writer.drain()
            try:
                data = await asyncio.wait_for(reader.read(4096), timeout=read_timeout)
            except asyncio.TimeoutError:
                raise AssertionError("server neither answered nor closed within the timeout")
            if data:
                raise AssertionError(f"server sent {data!r}; expected close without answer")
        finally:
            writer.close()


# ---------------------------------------------------------------- cases ---

async def case_fixture(name, root):
    """(a) Valid request -> exact fixture JSON."""
    mock = MockProcess(root, "--fixture", name)
    await mock.start()
    try:
        line, tail = await mock.ask()
        if not line.endswith(b"\n"):
            raise AssertionError(f"answer is not one \\n-terminated line: {line!r}")
        if tail:
            raise AssertionError(f"extra bytes after the answer: {tail!r}")
        answer = json.loads(line)
        expected = status_answer(name)
        if answer != expected:
            raise AssertionError(f"answer {answer!r} != expected {expected!r}")
        # The wire form must be compact, like Vaultime's answer:
        wire = json.dumps(expected, separators=(",", ":")).encode() + b"\n"
        if line != wire:
            raise AssertionError(f"wire form {line!r} != {wire!r}")
    finally:
        await mock.stop()
    return "exact fixture JSON, one compact line"


async def case_null_answer(payload, root):
    """(b)/(c) Well-formed request with wrong v/ask -> {"v":1,"status":null}."""
    mock = MockProcess(root)
    await mock.start()
    try:
        line, tail = await mock.ask(payload)
        answer = json.loads(line)
        if answer != NULL_ANSWER:
            raise AssertionError(f"answer {answer!r} != {NULL_ANSWER!r}")
        if tail:
            raise AssertionError(f"extra bytes after the answer: {tail!r}")
    finally:
        await mock.stop()
    return "answered {\"v\":1,\"status\":null}"


async def case_silent_close(payload, root, label):
    """(d)/(d2)/(e) Close without answering, no bytes back."""
    mock = MockProcess(root)
    await mock.start()
    try:
        await mock.expect_silent_close(payload)
    finally:
        await mock.stop()
    return f"{label}: closed, no bytes back"


async def case_two_chunks(root):
    """(f) A line sent in two chunks >2 s apart -> closed, no bytes back."""
    mock = MockProcess(root)
    await mock.start()
    try:
        reader, writer = await asyncio.open_unix_connection(path=mock.sock)
        try:
            writer.write(b'{"v": 1, ')  # partial line, no "\n" yet
            await writer.drain()
            await asyncio.sleep(2.5)  # the mock's 2 s line window is over
            try:
                data = await asyncio.wait_for(reader.read(4096), timeout=3.0)
            except asyncio.TimeoutError:
                raise AssertionError("server did not close the stalled connection")
            if data:
                raise AssertionError(f"server sent {data!r}; expected close without answer")
        finally:
            writer.close()
    finally:
        await mock.stop()
    return "two chunks 2.5 s apart: closed, no bytes back"


async def case_busy(root):
    """(g) --busy 3: no answer within the first 3 s (connection stays
    open, silent), correct answer afterwards."""
    mock = MockProcess(root, "--busy", "3")
    await mock.start()
    try:
        reader, writer = await asyncio.open_unix_connection(path=mock.sock)
        try:
            writer.write(REQ)
            await writer.drain()
            # Inside the busy window: open and silent. A read that times
            # out proves both; data (incl. b"" = EOF) proves otherwise.
            try:
                data = await asyncio.wait_for(reader.read(4096), timeout=2.2)
            except asyncio.TimeoutError:
                pass
            else:
                raise AssertionError(
                    f"got {data!r} during the busy window; the connection "
                    "must stay open and silent"
                )
            # After the window (3 s from mock start): the answer arrives.
            line = await asyncio.wait_for(reader.readline(), timeout=4.0)
            answer = json.loads(line)
            expected = status_answer("idle")
            if answer != expected:
                raise AssertionError(f"answer {answer!r} != expected {expected!r}")
        finally:
            writer.close()
    finally:
        await mock.stop()
    return "silent inside the 3 s window, exact answer after it"


async def case_concurrent(root):
    """(h) Two concurrent clients both receive exactly one complete
    answer, no interleaving."""
    mock = MockProcess(root, "--fixture", "one_game")
    await mock.start()
    try:
        async def one_client():
            reader, writer = await asyncio.open_unix_connection(path=mock.sock)
            try:
                writer.write(REQ)
                await writer.drain()
                line = await asyncio.wait_for(reader.readline(), timeout=5.0)
                tail = await asyncio.wait_for(reader.read(4096), timeout=2.0)
                return line, tail
            finally:
                writer.close()

        results = await asyncio.gather(one_client(), one_client())
        expected = status_answer("one_game")
        for line, tail in results:
            if not line.endswith(b"\n"):
                raise AssertionError(f"answer is not one complete line: {line!r}")
            if tail:
                raise AssertionError(f"extra bytes after the answer: {tail!r}")
            answer = json.loads(line)
            if answer != expected:
                raise AssertionError(f"answer {answer!r} != expected {expected!r}")
    finally:
        await mock.stop()
    return "both clients got exactly one complete answer"


async def case_eof_survives(root):
    """Bonus: a connection that closes without sending anything must not
    choke the mock; it still serves a valid request afterwards."""
    mock = MockProcess(root)
    await mock.start()
    try:
        _reader, writer = await asyncio.open_unix_connection(path=mock.sock)
        writer.close()
        await asyncio.sleep(0.1)
        line, tail = await mock.ask()
        answer = json.loads(line)
        if answer != status_answer("idle"):
            raise AssertionError(f"answer {answer!r} != idle fixture")
    finally:
        await mock.stop()
    return "EOF before data: closed, mock survived"


async def case_sequence(root):
    """Bonus: --sequence cycles fixtures; running and played_* change
    across cycles (interval 0.5 s, reads ~1.5 s apart -> >= 3 cycles,
    so a different fixture is guaranteed)."""
    mock = MockProcess(root, "--sequence", "--interval", "0.5")
    await mock.start()
    try:
        line1, _ = await mock.ask()
        await asyncio.sleep(1.5)
        line2, _ = await mock.ask()
        first = json.loads(line1)["status"]
        second = json.loads(line2)["status"]
        if first["running"] == second["running"]:
            raise AssertionError(f"running did not change across cycles: {first!r}")
        if first["played_today_ms"] == second["played_today_ms"]:
            raise AssertionError(f"played_today_ms did not change across cycles: {first!r}")
        for status in (first, second):
            if status["version"] != "0.9.0-mock" or status["recent_days"] != 7:
                raise AssertionError(f"bad constants in {status!r}")
    finally:
        await mock.stop()
    return f"sequence advanced: {first['running']} -> {second['running']}"


async def run_case(label, coro, results):
    t0 = time.monotonic()
    try:
        detail = await coro
        ok = True
    except Exception as exc:  # noqa: BLE001 — a failing case must not kill the run
        ok = False
        detail = f"{type(exc).__name__}: {exc}"
    dt = time.monotonic() - t0
    print(f"{'PASS' if ok else 'FAIL'}  {label}  ({dt:.1f}s)")
    if not ok:
        print(f"      {detail}")
    results.append((label, ok))


async def amain():
    root = tempfile.mkdtemp(prefix="vaultime-mock-smoke-", dir="/tmp")
    results = []
    try:
        for name in ("idle", "one_game", "two_games", "hidden_game", "key_waits"):
            subdir = tempfile.mkdtemp(prefix=name + "-", dir=root)
            await run_case(f"a/{name}: valid request -> exact fixture JSON",
                           case_fixture(name, subdir), results)
        await run_case('b: {"v":2,"ask":"status"} -> {"v":1,"status":null}',
                       case_null_answer(json.dumps({"v": 2, "ask": "status"}).encode() + b"\n",
                                        tempfile.mkdtemp(dir=root)), results)
        await run_case('c: {"v":1,"ask":"other"} -> {"v":1,"status":null}',
                       case_null_answer(json.dumps({"v": 1, "ask": "other"}).encode() + b"\n",
                                        tempfile.mkdtemp(dir=root)), results)
        await run_case("d: malformed line -> closed, no bytes back",
                       case_silent_close(b"this is not json\n",
                                         tempfile.mkdtemp(dir=root), "malformed line"), results)
        await run_case("d2: JSON non-object ([1,2]) -> closed, no bytes back",
                       case_silent_close(b"[1, 2]\n",
                                         tempfile.mkdtemp(dir=root), "non-object JSON"), results)
        long_line = b'{"v": 1, "ask": "status"}' + b" " * 10 + b"\n"  # 36 bytes incl. \n
        assert len(long_line) == 36, len(long_line)
        await run_case("e: 36-byte request line -> closed, no bytes back",
                       case_silent_close(long_line,
                                         tempfile.mkdtemp(dir=root), "36-byte line"), results)
        boundary = json.dumps({"v": 4294967295, "ask": "status"}).encode() + b"\n"
        assert len(boundary) == 35, len(boundary)
        await run_case("e2: exactly-35-byte line (v=4294967295) -> answered null (boundary)",
                       case_null_answer(boundary,
                                        tempfile.mkdtemp(dir=root)), results)
        await run_case("f: line in two chunks >2 s apart -> closed, no bytes back",
                       case_two_chunks(tempfile.mkdtemp(dir=root)), results)
        await run_case("g: --busy 3 -> silent first 3 s, correct answer after",
                       case_busy(tempfile.mkdtemp(dir=root)), results)
        await run_case("h: two concurrent clients -> one complete answer each",
                       case_concurrent(tempfile.mkdtemp(dir=root)), results)
        await run_case("i: EOF before any data -> mock survives, still serves",
                       case_eof_survives(tempfile.mkdtemp(dir=root)), results)
        await run_case("l: --sequence cycles fixtures across cycles",
                       case_sequence(tempfile.mkdtemp(dir=root)), results)
    finally:
        shutil.rmtree(root, ignore_errors=True)

    failed = [label for label, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} PASS")
    return 1 if failed else 0


def main():
    return asyncio.run(amain())


if __name__ == "__main__":
    sys.exit(main())
