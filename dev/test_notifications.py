#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Clusters
"""Hub-level tests for autostart settings and actionable notifications."""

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

from autostart import GameModeSession  # noqa: E402
from plugin_state import PluginStateStore  # noqa: E402
from state_hub import (  # noqa: E402
    EVENT_NOTIFICATION,
    StateHub,
)
from supervisor import (  # noqa: E402
    LoadAction,
    LoadReport,
    StartOutcome,
    SupervisorResult,
)


UID = 1000


def ready(session_id="session-a"):
    return GameModeSession(
        known=True, active=True, ready=True, id=session_id, display=":0"
    )


class FakeProbe:
    def __init__(self, session=None):
        self.session = session or ready()

    async def probe(self):
        return self.session


class Recorder:
    def __init__(self):
        self.events = []

    def __call__(self, name, payload):
        self.events.append((name, payload))

    def payloads(self, name):
        return [payload for event, payload in self.events if event == name]


class FakeSupervisor:
    def __init__(self, *, running=False, start_result=None, stop_result=None):
        self.running = running
        self.adopted = False
        self.last_exit = None
        self.start_result = start_result or SupervisorResult(
            outcome=StartOutcome.STARTED, detail="started"
        )
        self.stop_result = stop_result or SupervisorResult(
            outcome=StartOutcome.STOPPED, detail="stopped"
        )
        self.starts = 0

    async def start(self):
        self.starts += 1
        self.running = self.start_result.outcome is StartOutcome.STARTED
        return self.start_result

    async def stop(self):
        self.running = False
        return self.stop_result

    async def on_load(self):
        return LoadReport(action=LoadAction.CLEAN)


class NotificationHubTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="vaultime-notifications-")
        self.addCleanup(self._tmp.cleanup)
        self.recorder = Recorder()
        self.store = PluginStateStore()
        self.probe = FakeProbe()
        self.supervisor = FakeSupervisor()
        self.hub = StateHub(
            home=self._tmp.name,
            uid=UID,
            supervisor=self.supervisor,
            emit=self.recorder,
            state_store=self.store,
            session_probe=self.probe,
        )

    async def asyncTearDown(self):
        await self.hub.stop_tasks()

    async def test_normal_and_already_counting_exits_are_silent(self):
        await self.hub.on_load()
        for outcome, code in (
            (StartOutcome.ENDED_OK, 0),
            (StartOutcome.ALREADY_COUNTING, 13),
        ):
            result = SupervisorResult(outcome=outcome, exit_code=code, detail="normal")
            self.supervisor.last_exit = result
            self.hub.on_unit_exit(result)
        self.assertEqual(self.recorder.payloads(EVENT_NOTIFICATION), [])

    async def test_abnormal_exit_emits_one_persistent_toast(self):
        await self.hub.on_load()
        await self.hub._call_start_autostart()
        result = SupervisorResult(
            outcome=StartOutcome.FAILED, exit_code=1, detail="boom"
        )
        self.supervisor.running = False
        self.supervisor.last_exit = result
        self.hub.on_unit_exit(result)
        self.hub.on_unit_exit(result)  # duplicate delivery must not duplicate toast
        payloads = self.recorder.payloads(EVENT_NOTIFICATION)
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["kind"], "unexpected_exit")
        self.assertEqual(payloads[0]["title"], "Vaultime stopped unexpectedly")
        self.assertEqual(len(self.store.notifications()), 1)
        ack = await self.hub.call_ack_notification(payloads[0]["id"])
        self.assertTrue(ack["ok"])
        self.assertEqual(self.store.notifications(), [])

    async def test_autostart_refusal_uses_startup_notification(self):
        await self.hub.on_load()
        result = SupervisorResult(
            outcome=StartOutcome.REFUSED_NO_DATA_FOLDER,
            exit_code=10,
            detail="open Vaultime in Desktop Mode",
        )
        self.supervisor.start_result = result
        await self.hub._call_start_autostart()
        self.supervisor.last_exit = result
        self.hub.on_unit_exit(result)
        payloads = self.recorder.payloads(EVENT_NOTIFICATION)
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["kind"], "autostart_failed")
        self.assertIn("Desktop Mode", payloads[0]["body"])

    async def test_retry_soon_is_deferred_until_the_retry_fails(self):
        await self.hub.on_load()
        self.store.set_autostart(True)
        self.hub._autostart._retry_delay_s = 0.01
        await self.hub._call_start_autostart()
        retry = SupervisorResult(
            outcome=StartOutcome.RETRY_SOON, exit_code=15, detail="still quitting"
        )
        self.supervisor.running = False
        self.supervisor.last_exit = retry
        self.hub.on_unit_exit(retry)
        self.assertEqual(self.recorder.payloads(EVENT_NOTIFICATION), [])

        # Let the coordinator's single delayed retry run.  The fake supervisor
        # starts successfully again, then returns the same transient exit once.
        await asyncio.sleep(0.02)
        await self.hub._autostart.refresh()
        self.assertEqual(self.supervisor.starts, 2)
        self.supervisor.running = False
        self.supervisor.last_exit = retry
        self.hub.on_unit_exit(retry)
        payloads = self.recorder.payloads(EVENT_NOTIFICATION)
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["kind"], "autostart_failed")

    async def test_manual_stop_suppresses_same_session_across_hub_restart(self):
        # An already-running unit prevents the initial automatic start.  Stop
        # then succeeds and must persist suppression for this exact session.
        self.supervisor.running = True
        self.store.set_autostart(True)
        await self.hub.on_load()
        self.assertEqual(self.supervisor.starts, 0)
        stopped = await self.hub.call_stop()
        self.assertEqual(stopped["outcome"], "stopped")
        self.assertTrue(self.store.is_suppressed("session-a"))

        # Simulate a Decky backend restart with the same session and store.
        second_supervisor = FakeSupervisor()
        second_recorder = Recorder()
        second_hub = StateHub(
            home=self._tmp.name,
            uid=UID,
            supervisor=second_supervisor,
            emit=second_recorder,
            state_store=self.store,
            session_probe=self.probe,
        )
        try:
            await second_hub.on_load()
            self.assertEqual(second_supervisor.starts, 0)
            self.probe.session = ready("session-b")
            await second_hub.on_load()
            self.assertEqual(second_supervisor.starts, 1)
        finally:
            await second_hub.stop_tasks()

    async def test_exit_during_manual_stop_is_not_a_crash_notification(self):
        await self.hub.on_load()

        async def stop_and_deliver_failure():
            result = SupervisorResult(
                outcome=StartOutcome.FAILED, exit_code=1, detail="stop raced exit"
            )
            self.supervisor.last_exit = result
            self.hub.on_unit_exit(result)
            return SupervisorResult(outcome=StartOutcome.STOPPED, detail="stopped")

        self.supervisor.stop = stop_and_deliver_failure
        result = await self.hub.call_stop()
        self.assertEqual(result["outcome"], "stopped")
        self.assertEqual(self.recorder.payloads(EVENT_NOTIFICATION), [])

    async def test_late_exit_after_successful_manual_stop_is_silent(self):
        await self.hub.on_load()
        for outcome in (StartOutcome.FAILED, StartOutcome.UNKNOWN_EXIT):
            await self.hub.call_start()
            stopped = await self.hub.call_stop()
            self.assertEqual(stopped["outcome"], "stopped")
            # Force the in-memory expected-stop guard to do the work; the
            # persisted session suppression is a separate restart safeguard.
            self.store.clear_suppression("session-a")
            result = SupervisorResult(
                outcome=outcome, exit_code=1, detail="late stop exit"
            )
            self.supervisor.last_exit = result
            self.hub.on_unit_exit(result)
            self.assertEqual(self.recorder.payloads(EVENT_NOTIFICATION), [])

    async def test_new_manual_start_ends_previous_stop_suppression(self):
        await self.hub.on_load()
        await self.hub.call_start()
        await self.hub.call_stop()
        await self.hub.call_start()
        result = SupervisorResult(
            outcome=StartOutcome.FAILED, exit_code=1, detail="new run crashed"
        )
        self.supervisor.last_exit = result
        self.hub.on_unit_exit(result)
        payloads = self.recorder.payloads(EVENT_NOTIFICATION)
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["kind"], "unexpected_exit")

    async def test_adopted_exit_during_load_is_buffered_until_session_ready(self):
        result = SupervisorResult(
            outcome=StartOutcome.FAILED, exit_code=1, detail="adopted unit crashed"
        )

        async def adopt_and_deliver_exit():
            # The real supervisor starts its adopt watcher here.  Deliver the
            # watcher result before StateHub performs the first session probe.
            self.supervisor.adopted = True
            self.supervisor.last_exit = result
            self.hub.on_unit_exit(result)
            return LoadReport(action=LoadAction.ADOPTED, detail="adopted")

        self.supervisor.on_load = adopt_and_deliver_exit
        await self.hub.on_load()
        payloads = self.recorder.payloads(EVENT_NOTIFICATION)
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["kind"], "unexpected_exit")
        self.assertEqual(payloads[0]["detail"], "adopted unit crashed")

        # A repeated callback and another session refresh must not duplicate
        # the buffered notification.
        self.hub.on_unit_exit(result)
        await self.hub._autostart.refresh()
        self.assertEqual(len(self.recorder.payloads(EVENT_NOTIFICATION)), 1)
        self.assertEqual(len(self.store.notifications()), 1)

    async def test_notification_persistence_failure_is_not_emitted(self):
        await self.hub.on_load()
        self.store.add_notification = lambda **kwargs: None
        self.store._last_error = "disk full"
        self.hub._notify(kind="x", title="t", body="b")
        self.assertEqual(self.recorder.payloads(EVENT_NOTIFICATION), [])

    async def test_ack_persistence_failure_includes_store_error(self):
        item = self.store.add_notification(kind="x", title="t", body="b")
        original_ack = self.store.ack_notification
        self.store.ack_notification = lambda notification_id: False
        self.store._last_error = "disk full"
        result = await self.hub.call_ack_notification(item["id"])
        self.assertFalse(result["ok"])
        self.assertIn("disk full", result["detail"])

        self.store.ack_notification = original_ack
        self.store._last_error = None
        missing = await self.hub.call_ack_notification("missing-id")
        self.assertEqual(missing, {"ok": False, "detail": "notification not found"})

    async def test_set_autostart_failure_includes_store_error(self):
        self.store.set_autostart = lambda enabled: False
        self.store._last_error = "disk full"
        result = await self.hub.call_set_autostart(True)
        self.assertFalse(result["ok"])
        self.assertIn("disk full", result["detail"])

    async def test_stop_suppression_failure_is_visible(self):
        self.supervisor.running = True
        self.store.set_autostart(True)
        await self.hub.on_load()
        self.store.suppress_session = lambda session_id: False
        self.store._last_error = "disk full"
        result = await self.hub.call_stop()
        self.assertEqual(result["outcome"], "stopped")
        self.assertIn("disk full", result["suppression_error"])
        self.assertIn("disk full", result["detail"])

    async def test_settings_slice_exposes_read_only_and_error(self):
        self.assertEqual(
            self.hub.get_state()["settings"],
            {"autostart": False, "state_read_only": False, "state_error": None},
        )
        settings_dir = os.path.join(self._tmp.name, "settings")
        os.makedirs(settings_dir)
        with open(os.path.join(settings_dir, "settings.json"), "w", encoding="utf-8") as fh:
            fh.write("{corrupt")
        corrupt = PluginStateStore(settings_dir=settings_dir)
        hub = StateHub(
            home=self._tmp.name, uid=UID, supervisor=FakeSupervisor(),
            emit=self.recorder, state_store=corrupt,
        )
        settings = hub.get_state()["settings"]
        self.assertTrue(settings["state_read_only"])
        self.assertIn("settings.json", settings["state_error"])
        await hub.stop_tasks()

    async def test_settings_and_notification_rpc_shapes(self):
        result = await self.hub.call_set_autostart(True)
        self.assertEqual(result, {"ok": True, "autostart": True})
        self.assertTrue(self.hub.get_state()["settings"]["autostart"])
        invalid = await self.hub.call_set_autostart("yes")
        self.assertFalse(invalid["ok"])
        item = self.store.add_notification(kind="x", title="t", body="b")
        self.assertEqual(await self.hub.call_get_notifications(), [item])
        self.assertEqual(
            await self.hub.call_ack_notification(item["id"]), {"ok": True}
        )
        self.assertEqual(await self.hub.call_get_notifications(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
