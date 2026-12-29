#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Clusters
"""Tests for plugin-owned persistent settings and the notification outbox."""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _path in (HERE, ROOT):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import plugin_state  # noqa: E402
from plugin_state import PluginStateStore  # noqa: E402


class PluginStateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="vaultime-plugin-state-")
        self.addCleanup(self._tmp.cleanup)
        self.settings_dir = os.path.join(self._tmp.name, "settings")
        self.runtime_dir = os.path.join(self._tmp.name, "runtime")

    def store(self):
        return PluginStateStore(
            settings_dir=self.settings_dir, runtime_dir=self.runtime_dir
        )

    def test_writes_fsync_file_and_directory(self):
        # Atomicity alone is not durability: a power loss must not roll
        # back a write whose replace() already succeeded.
        store = self.store()
        with mock.patch.object(plugin_state.os, "fsync") as fsync:
            self.assertTrue(store.set_autostart(True))
        # One fsync for the temp file, one for the directory entry.
        self.assertEqual(fsync.call_count, 2)

    def test_default_is_off_and_setting_survives_reopen(self):
        store = self.store()
        self.assertFalse(store.autostart)
        self.assertTrue(store.set_autostart(True))
        self.assertTrue(self.store().autostart)
        with open(os.path.join(self.settings_dir, "settings.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["autostart"], True)
        self.assertTrue(store.set_autostart(False))
        self.assertFalse(self.store().autostart)

    def test_stop_suppression_survives_reopen_and_is_session_scoped(self):
        store = self.store()
        self.assertTrue(store.suppress_session("session-a"))
        self.assertTrue(store.is_suppressed("session-a"))
        self.assertFalse(store.is_suppressed("session-b"))
        reopened = self.store()
        self.assertTrue(reopened.is_suppressed("session-a"))
        self.assertTrue(reopened.clear_suppression("session-a"))
        self.assertFalse(self.store().is_suppressed("session-a"))

    def test_notifications_persist_until_acknowledged(self):
        store = self.store()
        item = store.add_notification(
            kind="autostart_failed",
            title="Vaultime did not start",
            body="missing setup",
            detail="journal hint",
        )
        self.assertIsNotNone(item)
        self.assertEqual(item["kind"], "autostart_failed")
        self.assertEqual(self.store().notifications(), [item])
        self.assertTrue(self.store().ack_notification(item["id"]))
        self.assertEqual(self.store().notifications(), [])
        self.assertFalse(self.store().ack_notification(item["id"]))

    def test_transient_read_error_is_degraded_and_blocks_overwrite(self):
        os.makedirs(self.settings_dir, exist_ok=True)
        settings_path = os.path.join(self.settings_dir, "settings.json")
        with open(settings_path, "w", encoding="utf-8") as fh:
            json.dump({"autostart": True}, fh)
        with open(settings_path, encoding="utf-8") as fh:
            original = fh.read()
        real_open = open

        def flaky_open(file, *args, **kwargs):
            if os.fspath(file) == settings_path:
                raise OSError("transient read failure")
            return real_open(file, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=flaky_open):
            store = self.store()

        self.assertTrue(store.read_only)
        self.assertTrue(store.degraded)
        self.assertIn("transient read failure", store.error)
        # Defaults are visible for compatibility, but are not authoritative.
        self.assertFalse(store.autostart)
        self.assertFalse(store.set_autostart(False))
        self.assertFalse(store.suppress_session("session-a"))
        self.assertIsNone(
            store.add_notification(kind="x", title="t", body="b")
        )
        with open(settings_path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), original)
        self.assertFalse(
            os.path.exists(os.path.join(self.runtime_dir, "runtime.json"))
        )

    def test_invalid_files_are_read_only_and_preserved(self):
        os.makedirs(self.settings_dir, exist_ok=True)
        os.makedirs(self.runtime_dir, exist_ok=True)
        settings_path = os.path.join(self.settings_dir, "settings.json")
        runtime_path = os.path.join(self.runtime_dir, "runtime.json")
        with open(settings_path, "w", encoding="utf-8") as fh:
            fh.write("not json")
        with open(runtime_path, "w", encoding="utf-8") as fh:
            fh.write("[]")
        with open(settings_path, encoding="utf-8") as fh:
            original_settings = fh.read()
        with open(runtime_path, encoding="utf-8") as fh:
            original_runtime = fh.read()

        store = self.store()
        self.assertTrue(store.read_only)
        self.assertTrue(store.degraded)
        self.assertIsNotNone(store.error)
        self.assertFalse(store.autostart)
        self.assertEqual(store.notifications(), [])
        self.assertFalse(store.set_autostart(True))
        self.assertFalse(store.clear_suppression("session-a"))
        self.assertIsNone(
            store.add_notification(kind="x", title="t", body="b")
        )
        with open(settings_path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), original_settings)
        with open(runtime_path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), original_runtime)

    def test_failed_setting_write_rolls_back(self):
        store = self.store()
        with mock.patch.object(plugin_state, "_write_json", return_value=False):
            self.assertFalse(store.set_autostart(True))
        self.assertFalse(store.autostart)
        self.assertIn("settings.json", store.error)
        self.assertFalse(self.store().autostart)

    def test_failed_suppress_write_rolls_back(self):
        store = self.store()
        self.assertTrue(store.suppress_session("session-a"))
        with mock.patch.object(plugin_state, "_write_json", return_value=False):
            self.assertFalse(store.suppress_session("session-b"))
        self.assertTrue(store.is_suppressed("session-a"))
        self.assertFalse(store.is_suppressed("session-b"))
        self.assertIn("runtime.json", store.error)
        reopened = self.store()
        self.assertTrue(reopened.is_suppressed("session-a"))
        self.assertFalse(reopened.is_suppressed("session-b"))

    def test_failed_clear_write_rolls_back(self):
        store = self.store()
        self.assertTrue(store.suppress_session("session-a"))
        with mock.patch.object(plugin_state, "_write_json", return_value=False):
            self.assertFalse(store.clear_suppression("session-a"))
        self.assertTrue(store.is_suppressed("session-a"))
        self.assertIn("runtime.json", store.error)
        self.assertTrue(self.store().is_suppressed("session-a"))

    def test_failed_add_write_rolls_back(self):
        store = self.store()
        existing = store.add_notification(kind="existing", title="t", body="b")
        self.assertIsNotNone(existing)
        before = store.notifications()
        with mock.patch.object(plugin_state, "_write_json", return_value=False):
            result = store.add_notification(kind="new", title="t", body="b")
        self.assertIsNone(result)
        self.assertEqual(store.notifications(), before)
        self.assertIn("runtime.json", store.error)
        self.assertEqual(self.store().notifications(), before)

    def test_failed_ack_write_rolls_back(self):
        store = self.store()
        item = store.add_notification(kind="x", title="t", body="b")
        self.assertIsNotNone(item)
        with mock.patch.object(plugin_state, "_write_json", return_value=False):
            self.assertFalse(store.ack_notification(item["id"]))
        self.assertEqual(store.notifications(), [item])
        self.assertIn("runtime.json", store.error)
        self.assertEqual(self.store().notifications(), [item])
        # A missing ID is not a write failure and has no new error detail.
        self.assertFalse(store.ack_notification("missing"))
        self.assertIsNone(store.error)

    def test_memory_only_store_is_import_safe(self):
        store = PluginStateStore()
        self.assertTrue(store.set_autostart(True))
        self.assertTrue(store.autostart)
        item = store.add_notification(kind="x", title="t", body="b")
        self.assertIsNotNone(item)
        self.assertEqual(store.notifications(), [item])
        self.assertTrue(store.ack_notification(item["id"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
