#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Clusters
#
# DEV TOOL — never ships inside the plugin. Test suite for launchjson.py
# (the backend launch.json reader/watcher, Piece 4 / Milestone B). Every
# case runs on a temp HOME; nothing here touches the real player home.
#
# Run:  python3 dev/test_launchjson.py
# Exit code 0 = every test PASS, non-zero = at least one FAIL.
# Stdlib unittest only — no pytest, no pip.

import asyncio
import json
import logging
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock as unittest_mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (HERE, ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from launchjson import (  # noqa: E402
    DEFAULT_INTERVAL_S,
    LaunchInfo,
    LaunchJsonWatcher,
    LaunchState,
    MAX_LAUNCH_JSON_BYTES,
    default_launch_json_path,
    read_launch_json,
)

# The contract's location, spelled out independently of launchjson so the
# tests check the module against the contract, not against itself.
EXPECTED_TAIL = (".local", "share", "com.vaultime.app", "launch.json")

WATCHER_TASK_NAME = "vaultime-launchjson-watcher"


# ---------------------------------------------------------------- helpers ---


def launch_json_path(home):
    return os.path.join(home, *EXPECTED_TAIL)


def write_launch_json(home, content):
    """Write the whole file, like a Desktop-Mode Vaultime start would.
    ``content`` is bytes or str."""
    path = launch_json_path(home)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    mode = "wb" if isinstance(content, bytes) else "w"
    with open(path, mode) as fh:
        fh.write(content)
    return path


def remove_launch_json(home):
    os.unlink(launch_json_path(home))


def make_executable(root, name="Vaultime.AppImage", mode=0o755):
    """A regular file with the executable bit set — stands in for the real
    /home/deck/Vaultime.AppImage. Its content is irrelevant: launchjson
    must never open it."""
    path = os.path.join(root, name)
    with open(path, "wb") as fh:
        fh.write(b"not a real appimage; launchjson never opens this\n")
    os.chmod(path, mode)
    return path


def valid_body(path, version="0.9.0", **extra):
    """One well-formed launch.json body, compactly (as Vaultime writes)."""
    body = {"path": path, "version": version}
    body.update(extra)
    return json.dumps(body, separators=(",", ":")).encode()


def padded(body, total):
    """`body` + trailing JSON whitespace, exactly `total` bytes."""
    assert len(body) <= total, (len(body), total)
    return body + b" " * (total - len(body))


# ------------------------------------------------------------------ tests ---


class ReadLaunchJsonTests(unittest.TestCase):
    """read_launch_json(), end-to-end on a temp HOME."""

    def setUp(self):
        self._root = tempfile.mkdtemp(prefix="vaultime-launchjson-test-")
        self._home = os.path.join(self._root, "home")
        os.makedirs(self._home)

    def tearDown(self):
        shutil.rmtree(self._root, ignore_errors=True)

    # -- MISSING -----------------------------------------------------------

    def test_missing_nothing_under_home(self):
        """The player never opened Vaultime in Desktop Mode: the home
        exists but nothing is under it."""
        read = read_launch_json(self._home)
        self.assertIs(read.state, LaunchState.MISSING)
        self.assertIsNone(read.info)
        self.assertTrue(read.detail)
        self.assertFalse(read.good)

    def test_missing_partial_parent_tree(self):
        """.local/share exists but com.vaultime.app (and the file) do not."""
        os.makedirs(os.path.join(self._home, ".local", "share"))
        read = read_launch_json(self._home)
        self.assertIs(read.state, LaunchState.MISSING)
        self.assertIsNone(read.info)

    def test_missing_home_itself_absent(self):
        """backend_home pointing at a directory that does not exist at
        all is still just MISSING — never a crash."""
        read = read_launch_json(os.path.join(self._root, "no-such-home"))
        self.assertIs(read.state, LaunchState.MISSING)

    def test_missing_launch_json_is_a_directory(self):
        """A directory where the file should be cannot be read as a file:
        MISSING (the stat-race shape), never a crash."""
        os.makedirs(launch_json_path(self._home))
        read = read_launch_json(self._home)
        self.assertIs(read.state, LaunchState.MISSING)
        self.assertIsNone(read.info)

    # -- UNPARSABLE ---------------------------------------------------------

    def test_garbage_bytes(self):
        cases = [
            ("not even UTF-8", b"\xff\xfe\x00 garbage {"),
            ("UTF-8 but not JSON", "this is not json {".encode()),
        ]
        for label, content in cases:
            with self.subTest(case=label):
                write_launch_json(self._home, content)
                read = read_launch_json(self._home)
                self.assertIs(read.state, LaunchState.UNPARSABLE, read.detail)
                self.assertIsNone(read.info)
                self.assertTrue(read.detail)

    def test_json_not_an_object(self):
        cases = [
            ("array", b"[1, 2, 3]"),
            ("string", b'"just a string"'),
            ("number", b"42"),
            ("null", b"null"),
        ]
        for label, content in cases:
            with self.subTest(case=label):
                write_launch_json(self._home, content)
                read = read_launch_json(self._home)
                self.assertIs(read.state, LaunchState.UNPARSABLE, read.detail)

    def test_missing_version(self):
        exe = make_executable(self._root)
        write_launch_json(self._home, json.dumps({"path": exe}).encode())
        read = read_launch_json(self._home)
        self.assertIs(read.state, LaunchState.UNPARSABLE, read.detail)
        self.assertIn("version", read.detail)

    def test_version_not_a_string(self):
        exe = make_executable(self._root)
        cases = [
            ("version float", {"path": exe, "version": 0.9}),
            ("version null", {"path": exe, "version": None}),
            ("path int", {"path": 42, "version": "0.9.0"}),
            ("path list", {"path": [exe], "version": "0.9.0"}),
        ]
        for label, body in cases:
            with self.subTest(case=label):
                write_launch_json(self._home, json.dumps(body).encode())
                read = read_launch_json(self._home)
                self.assertIs(read.state, LaunchState.UNPARSABLE, read.detail)

    def test_file_larger_than_limit_is_unparsable(self):
        """65537 bytes > the 65536 cap: UNPARSABLE without parsing."""
        self.assertEqual(MAX_LAUNCH_JSON_BYTES, 65536)  # the contract's cap
        exe = make_executable(self._root)
        body = valid_body(exe)
        write_launch_json(self._home, padded(body, MAX_LAUNCH_JSON_BYTES + 1))
        read = read_launch_json(self._home)
        self.assertIs(read.state, LaunchState.UNPARSABLE, read.detail)
        self.assertIn("too large", read.detail)

    def test_file_exactly_at_limit_is_fine(self):
        """The boundary: exactly 65536 bytes parses (trailing whitespace
        is valid JSON) and the executable path checks out -> OK."""
        exe = make_executable(self._root)
        body = valid_body(exe)
        write_launch_json(self._home, padded(body, MAX_LAUNCH_JSON_BYTES))
        read = read_launch_json(self._home)
        self.assertIs(read.state, LaunchState.OK, read.detail)
        self.assertEqual(read.info, LaunchInfo(exe, "0.9.0"))

    # -- NOT_EXECUTABLE ------------------------------------------------------

    def test_relative_path(self):
        write_launch_json(self._home, valid_body("Vaultime.AppImage"))
        read = read_launch_json(self._home)
        self.assertIs(read.state, LaunchState.NOT_EXECUTABLE, read.detail)
        self.assertIn("absolute", read.detail)

    def test_path_names_a_directory(self):
        write_launch_json(self._home, valid_body(self._home))
        read = read_launch_json(self._home)
        self.assertIs(read.state, LaunchState.NOT_EXECUTABLE, read.detail)

    def test_path_not_executable(self):
        """A regular file WITHOUT the executable bit: the program is
        there but not runnable -> NOT_EXECUTABLE."""
        path = make_executable(self._root, mode=0o644)
        write_launch_json(self._home, valid_body(path))
        read = read_launch_json(self._home)
        self.assertIs(read.state, LaunchState.NOT_EXECUTABLE, read.detail)
        self.assertIn("executable", read.detail)

    def test_path_with_nul_byte_does_not_crash(self):
        """A pathological path (embedded NUL) cannot be checked at all:
        NOT_EXECUTABLE, never a crash."""
        body = json.dumps(
            {"path": "/home/deck\x00/Vaultime.AppImage", "version": "0.9.0"}
        ).encode()
        write_launch_json(self._home, body)
        read = read_launch_json(self._home)
        self.assertIs(read.state, LaunchState.NOT_EXECUTABLE, read.detail)

    # -- OK ------------------------------------------------------------------

    def test_ok_exact_parse(self):
        """The happy path: a chmod +x temp file named by an absolute
        path, parsed to the exact path/version. Unknown extra keys are
        tolerated (the contract may grow)."""
        exe = make_executable(self._root)
        write_launch_json(
            self._home, valid_body(exe, "0.9.0", future_key="tolerated", n=1)
        )
        read = read_launch_json(self._home)
        self.assertIs(read.state, LaunchState.OK, read.detail)
        self.assertEqual(read.info, LaunchInfo(path=exe, version="0.9.0"))
        self.assertEqual(read.detail, "")
        self.assertTrue(read.good)

    def test_backend_home_accepts_pathlib(self):
        exe = make_executable(self._root)
        write_launch_json(self._home, valid_body(exe))
        read = read_launch_json(Path(self._home))
        self.assertIs(read.state, LaunchState.OK, read.detail)
        self.assertEqual(read.info, LaunchInfo(exe, "0.9.0"))

    # -- logger injection -----------------------------------------------------

    def test_logger_gets_non_ok_reads_only(self):
        logger = logging.getLogger("test-launchjson")
        logger.handlers = []
        logger.setLevel(logging.DEBUG)
        records = []

        class _Collect(logging.Handler):
            def emit(self, record):
                records.append(record)

        logger.addHandler(_Collect())

        read_launch_json(self._home, logger=logger)  # MISSING
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].levelno, logging.DEBUG)

        exe = make_executable(self._root)
        write_launch_json(self._home, valid_body(exe))
        read_launch_json(self._home, logger=logger)  # OK: silent
        self.assertEqual(len(records), 1)

    # -- default_launch_json_path ----------------------------------------------

    def test_default_launch_json_path(self):
        """<player home>/.local/share/com.vaultime.app/launch.json,
        resolved from $HOME (the backend runs as the player)."""
        with unittest_mock.patch.dict(
            os.environ, {"HOME": "/some/player-home"}, clear=False
        ):
            expected = os.path.join(
                "/some/player-home", *EXPECTED_TAIL
            )
            self.assertEqual(default_launch_json_path(), expected)
        self.assertEqual(
            os.path.join(*EXPECTED_TAIL),
            os.path.join(".local", "share", "com.vaultime.app", "launch.json"),
        )


class LaunchJsonWatcherTests(unittest.IsolatedAsyncioTestCase):
    """LaunchJsonWatcher: the live flip the QAM panel needs."""

    def setUp(self):
        self._root = tempfile.mkdtemp(prefix="vaultime-launchjson-watch-")
        self._home = os.path.join(self._root, "home")
        os.makedirs(self._home)

    def tearDown(self):
        shutil.rmtree(self._root, ignore_errors=True)

    async def _wait_until(self, predicate, timeout_s, context):
        """Poll `predicate` until true; fail with `context` on timeout."""
        deadline = time.monotonic() + timeout_s
        while not predicate():
            if time.monotonic() > deadline:
                self.fail(f"timed out after {timeout_s:g} s; {context}")
            await asyncio.sleep(0.05)

    def _watcher_tasks(self):
        return [t for t in asyncio.all_tasks() if t.get_name() == WATCHER_TASK_NAME]

    async def test_live_flip_and_clean_stop(self):
        """No file -> MISSING baseline (no callback); create the valid
        file mid-poll -> on_update fires ONCE with OK; chmod -x ->
        NOT_EXECUTABLE; delete -> MISSING. stop() prompt, no orphan
        task, idempotent."""
        exe = make_executable(self._root)
        home = self._home
        updates = []
        watcher = LaunchJsonWatcher(home, interval_s=0.2, on_update=updates.append)
        try:
            await watcher.start()
            await self._wait_until(
                lambda: watcher.last_read is not None, 10, "first tick never landed"
            )
            self.assertIs(watcher.last_read.state, LaunchState.MISSING)
            self.assertEqual(
                updates, [], "the baseline read must not fire on_update"
            )

            # A valid file appears mid-poll: the QAM flips to ready live.
            write_launch_json(home, valid_body(exe))
            await self._wait_until(
                lambda: len(updates) >= 1,
                10,
                f"updates: {[u.state.value for u in updates]}",
            )
            self.assertEqual(len(updates), 1)
            self.assertIs(updates[0].state, LaunchState.OK)
            self.assertEqual(updates[0].info, LaunchInfo(exe, "0.9.0"))

            # Stable OK: further identical ticks fire nothing.
            await asyncio.sleep(0.6)  # ~3 more ticks at interval_s=0.2
            self.assertEqual(len(updates), 1, "on_update fired without a change")

            # chmod -x -> NOT_EXECUTABLE.
            os.chmod(exe, 0o644)
            await self._wait_until(
                lambda: len(updates) >= 2,
                10,
                f"updates: {[u.state.value for u in updates]}",
            )
            self.assertIs(updates[1].state, LaunchState.NOT_EXECUTABLE)

            # Delete -> MISSING.
            remove_launch_json(home)
            await self._wait_until(
                lambda: len(updates) >= 3,
                10,
                f"updates: {[u.state.value for u in updates]}",
            )
            self.assertIs(updates[2].state, LaunchState.MISSING)
            self.assertEqual(
                [u.state for u in updates],
                [LaunchState.OK, LaunchState.NOT_EXECUTABLE, LaunchState.MISSING],
            )
            self.assertIs(watcher.last_read.state, LaunchState.MISSING)

            # stop() is prompt, leaves no orphan task, is idempotent.
            t0 = time.monotonic()
            await watcher.stop()
            dt = time.monotonic() - t0
            self.assertLess(dt, 1.0, f"stop() took {dt:.2f} s")
            self.assertFalse(watcher.running)
            self.assertEqual(self._watcher_tasks(), [])
            await watcher.stop()  # no-op, must not raise
        finally:
            await watcher.stop()

    async def test_info_change_while_ok_fires(self):
        """Same state (OK) but path/version changed -> on_update fires:
        the QAM must re-render what we may start."""
        exe1 = make_executable(self._root, "Vaultime.AppImage")
        exe2 = make_executable(self._root, "Vaultime2.AppImage")
        home = self._home
        write_launch_json(home, valid_body(exe1, "0.9.0"))
        updates = []
        watcher = LaunchJsonWatcher(home, interval_s=0.2, on_update=updates.append)
        try:
            await watcher.start()
            await self._wait_until(
                lambda: watcher.last_read is not None
                and watcher.last_read.state is LaunchState.OK,
                10,
                f"last_read: {watcher.last_read}",
            )
            self.assertEqual(updates, [], "the baseline OK must not fire")

            # Version change, same path.
            write_launch_json(home, valid_body(exe1, "0.9.1"))
            await self._wait_until(
                lambda: len(updates) >= 1, 10, f"updates: {updates}"
            )
            self.assertIs(updates[0].state, LaunchState.OK)
            self.assertEqual(updates[0].info, LaunchInfo(exe1, "0.9.1"))

            # Path change.
            write_launch_json(home, valid_body(exe2, "0.9.1"))
            await self._wait_until(
                lambda: len(updates) >= 2, 10, f"updates: {updates}"
            )
            self.assertIs(updates[1].state, LaunchState.OK)
            self.assertEqual(updates[1].info, LaunchInfo(exe2, "0.9.1"))
        finally:
            await watcher.stop()

    async def test_callback_exception_does_not_kill_loop(self):
        """A misbehaving on_update must not stop the watching."""
        exe = make_executable(self._root)
        home = self._home
        calls = []

        def bad_update(read):
            calls.append(read)
            raise RuntimeError("boom")

        watcher = LaunchJsonWatcher(home, interval_s=0.2, on_update=bad_update)
        try:
            await watcher.start()
            await self._wait_until(
                lambda: watcher.last_read is not None, 10, "first tick"
            )
            write_launch_json(home, valid_body(exe))
            await self._wait_until(
                lambda: len(calls) >= 1, 10, f"calls: {len(calls)}"
            )
            self.assertTrue(watcher.running)
            remove_launch_json(home)
            await self._wait_until(
                lambda: len(calls) >= 2, 10, f"calls: {len(calls)}"
            )
            self.assertTrue(watcher.running, "the loop died after a callback raise")
            self.assertIs(calls[0].state, LaunchState.OK)
            self.assertIs(calls[1].state, LaunchState.MISSING)
        finally:
            await watcher.stop()

    async def test_start_idempotent(self):
        watcher = LaunchJsonWatcher(self._home, interval_s=0.2)
        try:
            await watcher.start()
            await watcher.start()  # no-op: one task only
            self.assertEqual(len(self._watcher_tasks()), 1)
        finally:
            await watcher.stop()
        self.assertEqual(self._watcher_tasks(), [])
        self.assertFalse(watcher.running)

    async def test_stop_without_start(self):
        watcher = LaunchJsonWatcher(self._home)
        await watcher.stop()  # no-op, must not raise
        self.assertFalse(watcher.running)
        self.assertIsNone(watcher.last_read)

    def test_defaults(self):
        """Default interval is 3.0 s; default home is the player's (~)."""
        self.assertEqual(DEFAULT_INTERVAL_S, 3.0)
        watcher = LaunchJsonWatcher()
        self.assertEqual(watcher.interval_s, 3.0)
        self.assertEqual(watcher.backend_home, os.path.expanduser("~"))
        self.assertFalse(watcher.running)
        self.assertIsNone(watcher.last_read)


if __name__ == "__main__":
    unittest.main(verbosity=2)