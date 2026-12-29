#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Clusters
#
# DEV TOOL — never ships inside the plugin. Test suite for the Piece 7
# (Milestone B) orphan-handling extension of supervisor.py: on_load()
# (ADOPT / CLEAN / REAP / UNKNOWN), the `adopted` property, and
# retry_advice / RETRY_SOON_DELAY_S.
#
# ANTI-REAL-SYSTEMD: every systemd/systemctl invocation here is
# intercepted by an injected dispatching stub (per-subcommand handlers,
# every call recorded). make_supervisor() refuses a missing
# subprocess_runner (so no test can fall through to the default real
# exec of a real systemd-run/systemctl), and the stub refuses any
# program other than systemctl and any unregistered subcommand. No
# test ever execs a real systemd-run/systemctl and never touches the
# real user systemd.
#
# Run:  python3 dev/test_orphan_guard.py
# Exit code 0 = every test PASS, non-zero = at least one FAIL.
# Stdlib unittest only — no pytest, no pip.

import asyncio
import os
import sys
import tempfile
import time
import unittest
from unittest import mock as unittest_mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (HERE, ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from supervisor import (  # noqa: E402
    JOURNAL_HINT,
    RETRY_SOON_DELAY_S,
    UNIT_NAME,
    GameModeSupervisor,
    LoadAction,
    LoadReport,
    StartOutcome,
    SupervisorResult,
    retry_advice,
)

# The contract values, spelled out independently of the module so a
# change to supervisor.py is caught here, not blessed by itself.
UNIT = "vaultime-game-mode"
UID = 1000


# ------------------------------------------------------------- fake runner ---


class _FakeProcess:
    """Minimal ``asyncio.subprocess.Process`` stand-in: only what the
    supervisor's on_load call sites use — ``communicate()`` (is-active,
    show probes, stop) and ``wait()`` (wait, reset-failed). ``delay`` is
    an optional zero-argument callable returning an awaitable
    (held-open process: the adopted unit is still counting)."""

    def __init__(self, *, exit_code=0, stdout=b"", stderr=b"", delay=None):
        self._exit_code = exit_code
        self._stdout = stdout
        self._stderr = stderr
        self._delay = delay
        self.returncode = None

    async def _settle(self):
        if self._delay is not None:
            await self._delay()
        self.returncode = self._exit_code

    async def communicate(self):
        await self._settle()
        return (self._stdout, self._stderr)

    async def wait(self):
        await self._settle()
        return self._exit_code


class SystemctlStub:
    """Injected ``subprocess_runner``: dispatches every systemctl call
    to the per-subcommand handler registered with ``on()``, and records
    EVERY ``(*argv, **kwargs)`` call. A call to another program, a
    missing ``--user``, or an unregistered subcommand is a test bug: it
    raises (the supervisor may swallow it into a result, but the
    test's own assertions catch it loudly). NEVER touches the real
    systemd."""

    def __init__(self):
        self.calls = []
        self._handlers = {}

    def on(self, subcommand, handler):
        """Register the handler for one systemctl subcommand (e.g.
        "is-active", "wait", "show", "stop", "reset-failed"). The
        handler is called with the full argv tail + kwargs and returns
        a process (or raises)."""
        self._handlers[subcommand] = handler
        return self

    async def __call__(self, program, *args, **kwargs):
        self.calls.append({"program": program, "argv": [program, *args], "kwargs": kwargs})
        if program != "systemctl":
            raise AssertionError(f"unexpected program in test: {program!r}")
        if not args or args[0] != "--user":
            raise AssertionError(f"systemctl call without --user in test: {args!r}")
        subcommand = args[1] if len(args) > 1 else ""
        handler = self._handlers.get(subcommand)
        if handler is None:
            raise AssertionError(f"unexpected systemctl subcommand in test: {subcommand!r}")
        return handler(*args, **kwargs)

    def argvs(self):
        return [call["argv"] for call in self.calls]

    def programs(self):
        return [call["program"] for call in self.calls]

    def subcommands(self):
        """The subcommand of every recorded systemctl call."""
        return [argv[2] for argv in self.argvs()]


def raiser(message):
    """A handler that raises (the probe itself failed: systemctl
    missing/broken)."""

    def boom(*args, **kwargs):
        raise OSError(2, message)

    return boom


# ------------------------------------------------------------- test base ---


class OrphanGuardTestBase(unittest.IsolatedAsyncioTestCase):
    """Temp-dir scaffolding + the ANTI-REAL-SYSTEMD guard."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="vaultime-orphan-")
        self.root = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        # Hermetic: the dev machine may export XDG_RUNTIME_DIR /
        # DBUS_SESSION_BUS_ADDRESS (a real bus may listen on it) or
        # APPIMAGE_EXTRACT_AND_RUN; the suite must not see them unless
        # a test sets them itself. Restored on cleanup.
        patcher = unittest_mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("XDG_RUNTIME_DIR", None)
        os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)
        os.environ.pop("APPIMAGE_EXTRACT_AND_RUN", None)

    def make_supervisor(self, *, runner, on_exit=None):
        """Build a supervisor with an EXPLICIT injected runner. The
        guard: a test that forgets to inject fails HERE, loudly — the
        default runner (a real exec of a real systemd-run/systemctl) is
        never reached from any test."""
        self.assertIsNotNone(
            runner,
            "tests must inject subprocess_runner — never fall through to "
            "real systemd-run/systemctl",
        )
        return GameModeSupervisor(
            home=self.root,
            uid=UID,
            env={"PATH": "/usr/bin"},
            subprocess_runner=runner,
            on_exit=on_exit,
        )

    async def wait_for_call(self, runner, argv, timeout=2.0):
        """Wait until ``argv`` shows up among runner's recorded calls.
        The adopt watcher is a task: it needs a loop iteration to take
        its first step, so an assertion right after on_load would race
        it."""
        deadline = time.monotonic() + timeout
        while argv not in runner.argvs():
            if time.monotonic() > deadline:
                self.fail(f"call {argv!r} never appeared; recorded: {runner.argvs()!r}")
            await asyncio.sleep(0.01)


# ----------------------------------------------------------------- ADOPT ---


class AdoptTests(OrphanGuardTestBase):
    """The ADOPT path: an orphaned unit is healthy and counting — the
    fresh backend adopts it and watches its end through the EXISTING
    exit table; a second start is refused while the watcher holds the
    unit-task slot."""

    async def test_adopt_active_orphan_then_exit_table(self):
        release = asyncio.Event()
        done = asyncio.Event()
        exits = []

        def on_exit(result):
            exits.append(result)
            done.set()

        runner = SystemctlStub()
        runner.on(
            "is-active", lambda *a, **kw: _FakeProcess(exit_code=0, stdout=b"active\n")
        )
        # The adopted unit is STILL counting: wait holds open until
        # released (a real `systemctl wait` blocks exactly like this).
        runner.on("wait", lambda *a, **kw: _FakeProcess(delay=release.wait, exit_code=0))
        # When the unit ends, its status reads 15 (RETRY_SOON).
        runner.on("show", lambda *a, **kw: _FakeProcess(exit_code=0, stdout=b"15\n"))
        sup = self.make_supervisor(runner=runner, on_exit=on_exit)

        report = await sup.on_load()
        self.assertIs(report.action, LoadAction.ADOPTED)
        self.assertTrue(sup.adopted)
        self.assertTrue(sup.running)  # the watcher holds the unit-task slot

        # The adopt watcher is outstanding: `systemctl --user wait
        # vaultime-game-mode`, held open (the unit still counts).
        wait_argv = ["systemctl", "--user", "wait", UNIT]
        await self.wait_for_call(runner, wait_argv)
        self.assertIn(wait_argv, runner.argvs())
        self.assertFalse(done.is_set())  # held, not settled
        self.assertTrue(sup.running)

        # While the watcher holds the slot: a start is refused through
        # the EXISTING single-flight — no second unit, ever.
        second = await sup.start()
        self.assertIs(second.outcome, StartOutcome.ALREADY_RUNNING)
        self.assertNotIn("systemd-run", runner.programs())

        # Release the adopted unit: wait returns (0), the status reads
        # 15 -> the EXISTING exit table maps it (RETRY_SOON), on_exit
        # fires with the very result last_exit holds.
        release.set()
        await asyncio.wait_for(done.wait(), timeout=5.0)
        self.assertEqual(len(exits), 1)
        self.assertIs(sup.last_exit.outcome, StartOutcome.RETRY_SOON)
        self.assertEqual(sup.last_exit.exit_code, 15)
        self.assertIs(sup.last_exit, exits[0])
        self.assertIn(JOURNAL_HINT, sup.last_exit.detail)  # exit-table plumbing
        self.assertFalse(sup.running)
        # Adoption ends with the unit: the flag must not stay sticky.
        self.assertFalse(sup.adopted)

    async def test_adopt_vanished_status_is_unknown_exit_never_raises(self):
        done = asyncio.Event()
        exits = []

        def on_exit(result):
            exits.append(result)
            done.set()

        runner = SystemctlStub()
        runner.on(
            "is-active", lambda *a, **kw: _FakeProcess(exit_code=0, stdout=b"active\n")
        )
        # wait exits nonzero (the unit vanished mid-watch)...
        runner.on("wait", lambda *a, **kw: _FakeProcess(exit_code=1))
        # ...and the status is no longer readable: "unknown".
        runner.on("show", lambda *a, **kw: _FakeProcess(exit_code=0, stdout=b"unknown\n"))
        sup = self.make_supervisor(runner=runner, on_exit=on_exit)

        report = await sup.on_load()  # must NOT raise
        self.assertIs(report.action, LoadAction.ADOPTED)
        self.assertTrue(sup.adopted)

        await asyncio.wait_for(done.wait(), timeout=5.0)
        self.assertEqual(len(exits), 1)
        self.assertIs(sup.last_exit.outcome, StartOutcome.UNKNOWN_EXIT)
        self.assertIn(
            "adopted unit ended before status was readable", sup.last_exit.detail
        )
        self.assertFalse(sup.running)
        self.assertFalse(sup.adopted)  # adoption ends on exit, never sticky
        # The exact watch + status-probe argvs.
        self.assertIn(["systemctl", "--user", "wait", UNIT], runner.argvs())
        self.assertIn(
            ["systemctl", "--user", "show", "-p", "ExecMainStatus", "--value", UNIT],
            runner.argvs(),
        )


# ----------------------------------------------------------------- CLEAN ---


class CleanTests(OrphanGuardTestBase):
    async def test_clean_when_unit_not_loaded(self):
        runner = SystemctlStub()
        runner.on(
            "is-active", lambda *a, **kw: _FakeProcess(exit_code=3, stdout=b"inactive\n")
        )
        runner.on("show", lambda *a, **kw: _FakeProcess(exit_code=0, stdout=b"not-found\n"))
        sup = self.make_supervisor(runner=runner)

        report = await sup.on_load()
        self.assertIsInstance(report, LoadReport)
        self.assertIs(report.action, LoadAction.CLEAN)
        self.assertFalse(sup.adopted)
        # Nothing to do: NO stop, NO reset-failed.
        self.assertNotIn("stop", runner.subcommands())
        self.assertNotIn("reset-failed", runner.subcommands())


# ------------------------------------------------------------------ REAP ---


class ReapTests(OrphanGuardTestBase):
    async def test_reap_lingering_unit(self):
        runner = SystemctlStub()
        runner.on(
            "is-active", lambda *a, **kw: _FakeProcess(exit_code=3, stdout=b"inactive\n")
        )
        runner.on("show", lambda *a, **kw: _FakeProcess(exit_code=0, stdout=b"loaded\n"))
        runner.on("stop", lambda *a, **kw: _FakeProcess(exit_code=0))
        runner.on("reset-failed", lambda *a, **kw: _FakeProcess(exit_code=0))
        sup = self.make_supervisor(runner=runner)

        report = await sup.on_load()
        self.assertIs(report.action, LoadAction.REAPED)
        self.assertFalse(sup.adopted)
        argvs = runner.argvs()
        stop_argv = ["systemctl", "--user", "stop", UNIT]
        reset_argv = ["systemctl", "--user", "reset-failed", UNIT]
        # Both attempted, exact argv, stop first.
        self.assertIn(stop_argv, argvs)
        self.assertIn(reset_argv, argvs)
        self.assertLess(argvs.index(stop_argv), argvs.index(reset_argv))
        # The report carries what happened.
        self.assertIn("loaded", report.detail)
        self.assertIn("stopped", report.detail)

    async def test_reap_is_best_effort_when_stop_and_reset_fail(self):
        runner = SystemctlStub()
        runner.on(
            "is-active", lambda *a, **kw: _FakeProcess(exit_code=3, stdout=b"inactive\n")
        )
        runner.on("show", lambda *a, **kw: _FakeProcess(exit_code=0, stdout=b"loaded\n"))
        runner.on("stop", raiser("systemctl broken"))
        runner.on("reset-failed", raiser("systemctl broken"))
        sup = self.make_supervisor(runner=runner)

        report = await sup.on_load()  # must NOT raise
        self.assertIs(report.action, LoadAction.REAPED)
        self.assertIn("reset-failed failed", report.detail)
        self.assertIn("stop_error", report.detail)  # stop's visible failure


# --------------------------------------------------------------- UNKNOWN ---


class UnknownTests(OrphanGuardTestBase):
    async def test_probe_failure_is_unknown_never_raises(self):
        # The systemctl probes THEMSELVES fail (systemctl missing /
        # broken): report UNKNOWN, never crash — the backend stays
        # usable (a later start() may run fresh once systemd answers).
        runner = SystemctlStub()
        boom = raiser("No such file or directory: 'systemctl'")
        runner.on("is-active", boom)
        runner.on("show", boom)
        sup = self.make_supervisor(runner=runner)

        report = await sup.on_load()  # must NOT raise
        self.assertIs(report.action, LoadAction.UNKNOWN)
        self.assertTrue(report.detail)
        self.assertFalse(sup.adopted)
        self.assertFalse(sup.running)

    async def test_show_nonzero_exit_is_unknown_and_never_reaps(self):
        # A failed show probe must not turn empty stdout into a LoadState
        # of "" and trigger stop/reset-failed on supposed residue.
        runner = SystemctlStub()
        runner.on(
            "is-active", lambda *a, **kw: _FakeProcess(exit_code=3, stdout=b"inactive\n")
        )
        runner.on(
            "show",
            lambda *a, **kw: _FakeProcess(
                exit_code=1, stdout=b"", stderr=b"Failed to connect to bus\n"
            ),
        )
        sup = self.make_supervisor(runner=runner)

        report = await sup.on_load()  # must NOT raise
        self.assertIs(report.action, LoadAction.UNKNOWN)
        self.assertIn("show LoadState", report.detail)
        self.assertEqual(runner.subcommands(), ["is-active", "show"])
        self.assertNotIn("stop", runner.subcommands())
        self.assertNotIn("reset-failed", runner.subcommands())

    async def test_show_empty_required_value_is_unknown_and_never_reaps(self):
        # Even a zero exit with no LoadState value is not proof of residue.
        runner = SystemctlStub()
        runner.on(
            "is-active", lambda *a, **kw: _FakeProcess(exit_code=3, stdout=b"inactive\n")
        )
        runner.on("show", lambda *a, **kw: _FakeProcess(exit_code=0, stdout=b" \n"))
        sup = self.make_supervisor(runner=runner)

        report = await sup.on_load()  # must NOT raise
        self.assertIs(report.action, LoadAction.UNKNOWN)
        self.assertEqual(runner.subcommands(), ["is-active", "show"])
        self.assertNotIn("stop", runner.subcommands())
        self.assertNotIn("reset-failed", runner.subcommands())

    async def test_show_nonzero_exit_ignores_even_a_value_looking_stdout(self):
        # Checking only for empty stdout would miss a failed probe that
        # happened to leave a plausible value behind.
        runner = SystemctlStub()
        runner.on(
            "is-active", lambda *a, **kw: _FakeProcess(exit_code=3, stdout=b"inactive\n")
        )
        runner.on("show", lambda *a, **kw: _FakeProcess(exit_code=1, stdout=b"loaded\n"))
        sup = self.make_supervisor(runner=runner)

        report = await sup.on_load()  # must NOT raise
        self.assertIs(report.action, LoadAction.UNKNOWN)
        self.assertEqual(runner.subcommands(), ["is-active", "show"])


# ----------------------------------------------------------- retry advice ---


class RetryAdviceTests(unittest.TestCase):
    """The plan-mandated RETRY_SOON / ALREADY_COUNTING advice: the
    testable seed Piece 8 shows in the QAM (the supervisor itself runs
    NO retry timers)."""

    def test_retry_soon_delay_constant(self):
        self.assertEqual(RETRY_SOON_DELAY_S, 10.0)

    def test_retry_soon_advice(self):
        advice = retry_advice(SupervisorResult(outcome=StartOutcome.RETRY_SOON))
        self.assertIn("10", advice)  # ~10 s, quoted from the constant
        self.assertIn("120", advice)  # the 120 s it gave up after

    def test_already_counting_advice(self):
        advice = retry_advice(SupervisorResult(outcome=StartOutcome.ALREADY_COUNTING))
        self.assertIn("never start a second", advice)

    def test_other_outcomes_have_no_advice(self):
        advised = {StartOutcome.RETRY_SOON, StartOutcome.ALREADY_COUNTING}
        for outcome in StartOutcome:
            if outcome in advised:
                continue
            with self.subTest(outcome=outcome):
                self.assertEqual(retry_advice(SupervisorResult(outcome=outcome)), "")


# ------------------------------------------------- anti-real-systemd guard ---


class AntiRealSystemdGuardTests(OrphanGuardTestBase):
    async def test_make_supervisor_refuses_a_missing_runner(self):
        # The guard itself, verified: a supervisor under test must get
        # an EXPLICIT runner — one that would fall through to the
        # default (a real exec of a real systemd-run/systemctl) fails
        # at construction, loudly.
        with self.assertRaises(AssertionError):
            self.make_supervisor(runner=None)


if __name__ == "__main__":
    unittest.main(verbosity=2)