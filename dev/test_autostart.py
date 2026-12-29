#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Clusters
"""Tests for Game Mode probing and the one-attempt autostart coordinator.

Every systemctl invocation is intercepted by a fake runner.  No test falls
through to the real user systemd manager.
"""

import asyncio
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _path in (HERE, ROOT):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from autostart import (  # noqa: E402
    GAMESCOPE_SERVICE,
    AutostartManager,
    GameModeSession,
    GameModeSessionProbe,
)
from plugin_state import PluginStateStore  # noqa: E402


UID = 1000


def ready(session_id="session-a"):
    return GameModeSession(
        known=True, active=True, ready=True, id=session_id, display=":0"
    )


def inactive():
    return GameModeSession(known=True, active=False)


def not_ready(session_id="session-a"):
    return GameModeSession(known=True, active=True, ready=False, id=session_id)


class FakeProbe:
    def __init__(self, session):
        self.session = session
        self.calls = 0

    async def probe(self):
        self.calls += 1
        return self.session


class FakeProcess:
    def __init__(self, code=0, stdout=b"", stderr=b""):
        self.returncode = code
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self):
        return self._stdout, self._stderr


class FakeRunner:
    def __init__(
        self, active=True, invocation="invocation-a", error=None, invocation_error=None
    ):
        self.active = active
        self.invocation = invocation
        self.error = error
        self.invocation_error = invocation_error
        self.calls = []

    async def __call__(self, program, *args, **kwargs):
        self.calls.append((program, args, kwargs))
        if self.error is not None:
            raise self.error
        if args[1] == "is-active":
            if self.active:
                return FakeProcess(0, b"active\n")
            return FakeProcess(3, b"inactive\n")
        if args[1] == "show":
            if self.invocation_error is not None:
                raise self.invocation_error
            return FakeProcess(0, (self.invocation or "").encode() + b"\n")
        raise AssertionError(f"unexpected systemctl args: {args}")


class ManagerHarness:
    def __init__(
        self, probe, store, *, running=False, start_result=None, retry_delay_s=0.01
    ):
        self.probe = probe
        self.store = store
        self.running = running
        self.starts = []
        self.failures = []
        default_result = {
            "outcome": "started",
            "exit_code": None,
            "detail": "started",
            "blocked_by": [],
        }
        if start_result is None:
            self.start_results = [default_result]
        elif isinstance(start_result, list):
            self.start_results = list(start_result)
        else:
            self.start_results = [start_result]
        self.manager = AutostartManager(
            probe=probe,
            settings=store,
            start=self.start,
            is_running=lambda: self.running,
            on_failure=self.failures.append,
            interval_s=0.01,
            retry_delay_s=retry_delay_s,
        )

    async def start(self):
        self.starts.append(self.manager.current_session_id)
        result = (
            self.start_results.pop(0)
            if len(self.start_results) > 1
            else self.start_results[0]
        )
        self.running = result.get("outcome") == "started"
        return result


class AutostartManagerTests(unittest.IsolatedAsyncioTestCase):
    async def test_waits_for_ready_and_attempts_once_per_session(self):
        probe = FakeProbe(inactive())
        store = PluginStateStore()
        store.set_autostart(True)
        harness = ManagerHarness(probe, store)
        manager = harness.manager

        await manager.refresh()
        self.assertEqual(harness.starts, [])
        probe.session = not_ready()
        await manager.refresh()
        self.assertEqual(harness.starts, [])
        probe.session = ready("session-a")
        await manager.refresh()
        await manager.refresh()
        self.assertEqual(harness.starts, ["session-a"])

        # A new Game Mode invocation gets one new attempt, never a second
        # start while the previous unit is still running.
        harness.running = False
        probe.session = ready("session-b")
        await manager.refresh()
        self.assertEqual(harness.starts, ["session-a", "session-b"])
        await manager.stop()

    async def test_disabled_suppressed_and_existing_unit_do_not_start(self):
        probe = FakeProbe(ready("session-a"))
        store = PluginStateStore()
        harness = ManagerHarness(probe, store, running=True)
        await harness.manager.refresh()
        self.assertEqual(harness.starts, [])

        harness.running = False
        store.set_autostart(True)
        await harness.manager.setting_changed(True)
        await harness.manager.refresh()
        self.assertEqual(harness.starts, ["session-a"])

        # A fresh backend/manager with the same persistent suppression does
        # not override the user's Stop in that session.
        harness.running = False
        store.suppress_session("session-a")
        second = ManagerHarness(probe, store)
        await second.manager.refresh()
        self.assertEqual(second.starts, [])
        probe.session = ready("session-b")
        await second.manager.refresh()
        self.assertEqual(second.starts, ["session-b"])
        await harness.manager.stop()
        await second.manager.stop()

    async def test_failure_is_reported_only_once(self):
        probe = FakeProbe(ready())
        store = PluginStateStore()
        store.set_autostart(True)
        harness = ManagerHarness(
            probe,
            store,
            start_result={
                "outcome": "preflight_blocked",
                "exit_code": None,
                "detail": "data folder missing",
                "blocked_by": ["data_folder"],
            },
        )
        await harness.manager.refresh()
        await harness.manager.refresh()
        self.assertEqual(len(harness.failures), 1)
        self.assertEqual(harness.failures[0]["outcome"], "preflight_blocked")
        await harness.manager.stop()

    async def test_already_running_does_not_consume_attempt_before_preflight_failure(self):
        probe = FakeProbe(ready())
        store = PluginStateStore()
        store.set_autostart(True)
        already_running = {
            "outcome": "already_running",
            "exit_code": None,
            "detail": "manual start is still in flight",
            "blocked_by": [],
        }
        preflight_blocked = {
            "outcome": "preflight_blocked",
            "exit_code": None,
            "detail": "manual start failed preflight",
            "blocked_by": ["data_folder"],
        }
        started = {
            "outcome": "started",
            "exit_code": None,
            "detail": "started",
            "blocked_by": [],
        }
        harness = ManagerHarness(
            probe,
            store,
            start_result=[already_running, preflight_blocked, started],
        )

        await harness.manager.refresh()
        await harness.manager.refresh()
        await harness.manager.refresh()

        # The manual pre-spawn attempt does not consume the autostart attempt.
        # Once its preflight failure is visible, autostart can still start.
        self.assertEqual(harness.starts, ["session-a", "session-a", "session-a"])
        self.assertEqual(len(harness.failures), 1)
        await harness.manager.refresh()
        self.assertEqual(len(harness.starts), 3)
        await harness.manager.stop()

    async def test_retry_soon_gets_one_delayed_retry(self):
        probe = FakeProbe(ready())
        store = PluginStateStore()
        store.set_autostart(True)
        retry = {
            "outcome": "retry_soon",
            "exit_code": 15,
            "detail": "another tracker is quitting",
            "blocked_by": [],
        }
        harness = ManagerHarness(
            probe, store, start_result=[retry, {"outcome": "started"}], retry_delay_s=0.01
        )
        await harness.manager.refresh()
        self.assertEqual(len(harness.starts), 1)
        self.assertEqual(harness.failures, [])
        await asyncio.sleep(0.02)
        await harness.manager.refresh()
        await harness.manager.refresh()
        self.assertEqual(len(harness.starts), 2)
        self.assertEqual(harness.failures, [])
        await harness.manager.stop()

    async def test_second_retry_soon_is_reported_once(self):
        probe = FakeProbe(ready())
        store = PluginStateStore()
        store.set_autostart(True)
        retry = {
            "outcome": "retry_soon",
            "exit_code": 15,
            "detail": "another tracker is quitting",
            "blocked_by": [],
        }
        harness = ManagerHarness(
            probe, store, start_result=[retry, retry], retry_delay_s=0.01
        )
        await harness.manager.refresh()
        self.assertEqual(harness.failures, [])
        await asyncio.sleep(0.02)
        await harness.manager.refresh()
        await harness.manager.refresh()
        self.assertEqual(len(harness.starts), 2)
        self.assertEqual(len(harness.failures), 1)
        await harness.manager.stop()

    async def test_pause_and_resume_control_attempts(self):
        probe = FakeProbe(ready())
        store = PluginStateStore()
        store.set_autostart(True)
        harness = ManagerHarness(probe, store)
        await harness.manager.pause()
        await harness.manager.refresh()
        self.assertEqual(harness.starts, [])
        harness.manager.resume()
        await harness.manager.refresh()
        self.assertEqual(harness.starts, ["session-a"])
        await harness.manager.stop()

    async def test_toggle_off_on_does_not_clear_stop_suppression(self):
        probe = FakeProbe(ready("session-a"))
        store = PluginStateStore()
        harness = ManagerHarness(probe, store)
        await harness.manager.refresh()
        await harness.manager.suppress_current()
        self.assertTrue(store.is_suppressed("session-a"))

        await harness.manager.setting_changed(False)
        store.set_autostart(True)
        await harness.manager.setting_changed(True)
        await harness.manager.refresh()

        self.assertEqual(harness.starts, [])
        self.assertTrue(store.is_suppressed("session-a"))
        await harness.manager.stop()

    async def test_suppress_current_failure_is_logged_and_raises(self):
        import logging

        probe = FakeProbe(ready("session-a"))
        store = PluginStateStore()
        harness = ManagerHarness(probe, store)
        logger = logging.getLogger("test-autostart-suppress-failure")
        harness.manager._logger = logger
        await harness.manager.refresh()
        store.suppress_session = lambda session_id: False
        store._last_error = "disk full"
        with self.assertLogs(logger, level="ERROR") as logs:
            with self.assertRaisesRegex(RuntimeError, "disk full"):
                await harness.manager.suppress_current()
        self.assertTrue(any("disk full" in line for line in logs.output))
        self.assertFalse(store.is_suppressed("session-a"))

    async def test_suppress_current_survives_manager_restart(self):
        probe = FakeProbe(ready("session-a"))
        store = PluginStateStore()
        store.set_autostart(True)
        first = ManagerHarness(probe, store)
        await first.manager.refresh()
        self.assertEqual(first.starts, ["session-a"])
        first.running = False
        await first.manager.suppress_current()
        self.assertTrue(store.is_suppressed("session-a"))

        second = ManagerHarness(probe, store)
        await second.manager.refresh()
        self.assertEqual(second.starts, [])
        probe.session = ready("session-b")
        await second.manager.refresh()
        self.assertEqual(second.starts, ["session-b"])
        await first.manager.stop()
        await second.manager.stop()


class GameModeSessionProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="vaultime-session-probe-")
        self.addCleanup(self._tmp.cleanup)
        self.runtime = os.path.join(self._tmp.name, "run")
        os.makedirs(self.runtime)
        with open(os.path.join(self.runtime, "gamescope-environment"), "w", encoding="utf-8") as fh:
            fh.write("DISPLAY=:0\n")
        self.boot_id = os.path.join(self._tmp.name, "boot-id")
        with open(self.boot_id, "w", encoding="utf-8") as fh:
            fh.write("boot-test\n")

    def probe(self, runner):
        return GameModeSessionProbe(
            uid=UID,
            env={"PATH": "/usr/bin"},
            subprocess_runner=runner,
            runtime_dir=self.runtime,
            boot_id_path=self.boot_id,
        )

    async def test_active_ready_session_uses_service_and_display(self):
        runner = FakeRunner(active=True, invocation="invocation-a")
        session = await self.probe(runner).probe()
        self.assertTrue(session.known)
        self.assertTrue(session.active)
        self.assertTrue(session.ready)
        self.assertEqual(session.id, "invocation-a")
        self.assertEqual(session.display, ":0")
        self.assertEqual(
            [call[1] for call in runner.calls],
            [
                ("--user", "is-active", GAMESCOPE_SERVICE),
                ("--user", "show", "-p", "InvocationID", "--value", GAMESCOPE_SERVICE),
            ],
        )
        self.assertEqual(runner.calls[0][2]["env"]["XDG_RUNTIME_DIR"], "/run/user/1000")
        self.assertEqual(
            runner.calls[0][2]["env"]["DBUS_SESSION_BUS_ADDRESS"],
            "unix:path=/run/user/1000/bus",
        )

    async def test_inactive_and_unknown_are_distinct(self):
        inactive_session = await self.probe(FakeRunner(active=False)).probe()
        self.assertTrue(inactive_session.known)
        self.assertFalse(inactive_session.active)
        unknown_session = await self.probe(FakeRunner(error=OSError("no bus"))).probe()
        self.assertFalse(unknown_session.known)
        self.assertFalse(unknown_session.active)

    async def test_fallback_session_id_is_stable_across_probes(self):
        runner = FakeRunner(active=True, invocation="")
        probe = self.probe(runner)
        first = await probe.probe()
        second = await probe.probe()
        self.assertTrue(first.ready)
        self.assertEqual(first.id, second.id)
        self.assertTrue(first.id.startswith("boot-test:"))
        self.assertFalse(first.id_is_invocation)

    async def test_invocation_failure_and_recovery_keep_session_state(self):
        runner = FakeRunner(active=True, invocation="invocation-a")
        session_probe = self.probe(runner)
        store = PluginStateStore()
        store.set_autostart(True)
        retry = {
            "outcome": "retry_soon",
            "exit_code": 15,
            "detail": "another tracker is quitting",
            "blocked_by": [],
        }
        started = {
            "outcome": "started",
            "exit_code": None,
            "detail": "started",
            "blocked_by": [],
        }
        harness = ManagerHarness(
            session_probe,
            store,
            start_result=[retry, started],
            retry_delay_s=0.01,
        )
        manager = harness.manager
        await manager.refresh()
        self.assertEqual(manager.current_session_id, "invocation-a")
        self.assertEqual(harness.starts, ["invocation-a"])

        # A transient InvocationID failure produces a fallback observation,
        # but must not rotate the active session or clear its pending retry.
        runner.invocation_error = OSError("transient systemctl failure")
        await manager.refresh()
        self.assertEqual(manager.current_session_id, "invocation-a")
        self.assertEqual(len(harness.starts), 1)

        # Recovery with the same valid InvocationID is also not a transition.
        runner.invocation_error = None
        await manager.refresh()
        self.assertEqual(manager.current_session_id, "invocation-a")
        self.assertEqual(len(harness.starts), 1)

        # The original retry is still pending and can now run.
        await asyncio.sleep(0.02)
        await manager.refresh()
        self.assertEqual(len(harness.starts), 2)
        await manager.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
