#!/usr/bin/env python3
"""Tests for main.py's decky event-emitter discovery (_first_attr /
_hub_emit): verified Decky 3.3.1/4.0.0 expose only async `emit`;
candidates are tried in order, sync and async emitters both deliver."""

import asyncio
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import main  # noqa: E402


class EmitDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._saved_decky = main.decky

    def tearDown(self):
        main.decky = self._saved_decky

    def _fake_decky(self, **attrs):
        mod = types.ModuleType("fake-decky")
        import logging

        mod.logger = logging.getLogger("fake-decky")
        for name, fn in attrs.items():
            setattr(mod, name, fn)
        main.decky = mod
        return mod

    def test_emit_wins_over_fallback_names(self):
        self._fake_decky(emit=lambda *a: None, emit_event=lambda *a: None)
        self.assertIs(main._first_attr(main._EMIT_CANDIDATES), main.decky.emit)

    def test_missing_decky_returns_none(self):
        main.decky = None
        self.assertIsNone(main._first_attr(main._EMIT_CANDIDATES))

    async def test_async_emit_is_scheduled_and_delivered(self):
        delivered = []

        async def emit(event, *args):
            delivered.append((event, args))

        self._fake_decky(emit=emit)
        main._hub_emit("vaultime_state_changed", {"x": 1})
        await asyncio.sleep(0)
        self.assertEqual(delivered, [("vaultime_state_changed", ({"x": 1},))])

    async def test_sync_emit_is_called_directly(self):
        delivered = []
        self._fake_decky(emit=lambda event, *args: delivered.append((event, args)))
        main._hub_emit("vaultime_state_changed", {"x": 1})
        self.assertEqual(delivered, [("vaultime_state_changed", ({"x": 1},))])

    async def test_no_emitter_drops_without_raising(self):
        self._fake_decky()
        main._hub_emit("vaultime_state_changed", {})  # must not raise


if __name__ == "__main__":
    unittest.main()
