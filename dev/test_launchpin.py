#!/usr/bin/env python3
"""Tests for launchpin.PinStore: first-trust pinning, match, change."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from launchpin import PinState, PinStore  # noqa: E402


class PinStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.binary = os.path.join(self.dir, "Vaultime.AppImage")
        with open(self.binary, "wb") as fh:
            fh.write(b"fake vaultime v1")
        self.store = PinStore(settings_dir=self.dir)

    def tearDown(self):
        self._tmp.cleanup()

    def test_first_start_unpinned_then_pin_matches(self):
        state, _ = self.store.check(self.binary, "0.9.1")
        self.assertEqual(state, PinState.UNPINNED)
        self.assertTrue(self.store.pin_now(self.binary, "0.9.1"))
        state, _ = self.store.check(self.binary, "0.9.1")
        self.assertEqual(state, PinState.MATCH)

    def test_changed_binary_detected(self):
        self.assertTrue(self.store.pin_now(self.binary, "0.9.1"))
        with open(self.binary, "wb") as fh:
            fh.write(b"fake vaultime v2 - updated in Desktop Mode")
        state, _ = self.store.check(self.binary, "0.9.2")
        self.assertEqual(state, PinState.CHANGED)
        # Re-pinning (user confirmation) restores match.
        self.assertTrue(self.store.pin_now(self.binary, "0.9.2"))
        state, _ = self.store.check(self.binary, "0.9.2")
        self.assertEqual(state, PinState.MATCH)

    def test_missing_binary_is_changed_not_unpinned(self):
        self.assertTrue(self.store.pin_now(self.binary, "0.9.1"))
        os.unlink(self.binary)
        state, _ = self.store.check(self.binary, "0.9.1")
        self.assertEqual(state, PinState.CHANGED)

    def test_pin_survives_reload(self):
        self.assertTrue(self.store.pin_now(self.binary, "0.9.1"))
        state, _ = PinStore(settings_dir=self.dir).check(self.binary, "0.9.1")
        self.assertEqual(state, PinState.MATCH)

    def test_malformed_pin_file_is_unpinned(self):
        with open(os.path.join(self.dir, "launch_pin.json"), "w") as fh:
            fh.write("{not json")
        state, _ = PinStore(settings_dir=self.dir).check(self.binary, "0.9.1")
        self.assertEqual(state, PinState.UNPINNED)


if __name__ == "__main__":
    unittest.main()
