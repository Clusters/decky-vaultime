#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Clusters
#
# DEV TOOL — never ships inside the plugin. Test suite for preflight.py
# (the Vaultime Game Mode PREFLIGHT suite, Piece 5). Everything runs on
# temp dirs + injected callables: no Deck, no Vaultime, no network. The
# bus probe meets a real AF_UNIX listener; the disk check meets an
# injected disk_usage; the AppImage is a real temp file of known size.
#
# Run:  python3 dev/test_preflight.py
# Exit code 0 = every test PASS, non-zero = at least one FAIL.
# Stdlib unittest only — no pytest, no pip.

import os
import shutil
import socket
import sys
import tempfile
import types
import unittest
from unittest import mock as unittest_mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (HERE, ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from preflight import (  # noqa: E402
    APPIMAGE_COPY_SPARE_BYTES,
    CheckName,
    CheckState,
    Preflight,
    run_preflight,
)

# The contract value, spelled out independently of the module so a change
# to APPIMAGE_COPY_SPARE_BYTES is caught here, not blessed by itself
# (verified in Vaultime's appimage/mod.rs make_copy, 2026-12-17).
SPARE_BYTES = 500_000_000

# The data folder, spelled out independently of the module too.
DATA_RELPATH = os.path.join(".local", "share", "com.vaultime.app")

# A gamescope-environment file with the tolerated noise around the key
# line: comments, blank lines and other keys.
SCOPE_FILE = "# written by gamescope\n\nDISPLAY=:1\nWAYLAND_DISPLAY=wayland-0\n"


class PreflightTestBase(unittest.TestCase):
    """Temp-dir scaffolding: every check reads only what the test builds,
    and preflight itself never writes anywhere."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="vaultime-preflight-")
        self.root = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        # Hermetic: the dev machine may export DBUS_SESSION_BUS_ADDRESS
        # (and a real bus may listen on it); the suite must not see it
        # unless a test sets it itself. Restored on cleanup.
        patcher = unittest_mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)

    def path(self, *parts):
        return os.path.join(self.root, *parts)

    # -- environment builders ------------------------------------------

    def make_home(self, *, data_dir=True, db_name=None):
        """Build <root>/home with (optionally) the Vaultime data folder
        and (optionally) one database-looking file inside it."""
        home = self.path("home")
        data = os.path.join(home, DATA_RELPATH)
        if data_dir:
            os.makedirs(data, exist_ok=True)
        if db_name is not None:
            with open(os.path.join(data, db_name), "wb"):
                pass  # content is irrelevant: preflight never opens the db
        return home

    def listen(self, path):
        """Bind+listen an AF_UNIX socket at path; connectable until
        cleanup. Nothing is ever sent — preflight only connects and
        closes."""
        if os.path.lexists(path):
            os.unlink(path)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(path)
        sock.listen(1)
        self.addCleanup(sock.close)
        return sock

    def make_xdg(self, *, bus=True, gamescope=SCOPE_FILE):
        """Build <root>/run with (optionally) a listening bus socket at
        <run>/bus and a gamescope-environment file (gamescope=None means
        no file, "" an empty file). Returns the xdg dir."""
        xdg = self.path("run")
        os.makedirs(xdg, exist_ok=True)
        if bus:
            self.listen(os.path.join(xdg, "bus"))
        if gamescope is not None:
            with open(os.path.join(xdg, "gamescope-environment"), "w", encoding="utf-8") as fh:
                fh.write(gamescope)
        return xdg

    def make_appimage(self, size):
        """A real temp file of exactly `size` bytes."""
        path = self.path("Vaultime.AppImage")
        with open(path, "wb") as fh:
            fh.truncate(size)
        return path

    def fake_disk_usage(self, free):
        """An injected disk_usage callable reporting `free` bytes free."""

        def usage(_path):
            return types.SimpleNamespace(total=free * 2, used=free, free=free)

        return usage

    def all_pass_env(self, *, appimage_size=1_000_000, free=None):
        """A complete ALL-PASS environment as run_preflight kwargs.
        free=None leaves a generous margin above `needed`."""
        home = self.make_home(data_dir=True, db_name="vaultime.db")
        xdg = self.make_xdg(bus=True, gamescope=SCOPE_FILE)
        appimage = self.make_appimage(appimage_size)
        if free is None:
            free = appimage_size + SPARE_BYTES + 10_000_000
        return dict(
            home=home,
            xdg_runtime_dir=xdg,
            uid=1000,
            appimage_path=appimage,
            disk_usage=self.fake_disk_usage(free),
        )

    # -- helpers ---------------------------------------------------------

    def data_dir_of(self, env):
        return os.path.join(env["home"], DATA_RELPATH)

    def scope_path_of(self, env):
        return os.path.join(env["xdg_runtime_dir"], "gamescope-environment")

    def bus_path_of(self, env):
        return os.path.join(env["xdg_runtime_dir"], "bus")


# ------------------------------------------------------------ DATA_FOLDER ---


class DataFolderTests(PreflightTestBase):
    def test_missing_dir_fails_with_10(self):
        env = self.all_pass_env()
        shutil.rmtree(self.data_dir_of(env))
        pf = run_preflight(**env)
        result = pf.get(CheckName.DATA_FOLDER)
        self.assertIs(result.state, CheckState.FAIL)
        self.assertEqual(result.predicted_exit, 10)
        self.assertFalse(pf.ok)

    def test_dir_without_db_fails_with_10(self):
        env = self.all_pass_env()
        data = self.data_dir_of(env)
        os.unlink(os.path.join(data, "vaultime.db"))
        with open(os.path.join(data, "launch.json"), "wb") as fh:
            fh.write(b"{}")
        pf = run_preflight(**env)
        result = pf.get(CheckName.DATA_FOLDER)
        self.assertIs(result.state, CheckState.FAIL)
        self.assertEqual(result.predicted_exit, 10)
        self.assertFalse(pf.ok)

    def test_db_extensions_pass(self):
        # Vaultime does not contractually name the db file: every
        # documented extension guess must pass on its own.
        for db_name in ("vaultime.db", "vaultime.sqlite", "vaultime.sqlite3"):
            with self.subTest(db_name=db_name):
                env = self.all_pass_env()
                data = self.data_dir_of(env)
                for stale in os.listdir(data):
                    os.unlink(os.path.join(data, stale))
                with open(os.path.join(data, db_name), "wb"):
                    pass
                pf = run_preflight(**env)
                result = pf.get(CheckName.DATA_FOLDER)
                self.assertIs(result.state, CheckState.PASS)
                self.assertIsNone(result.predicted_exit)
                self.assertIn(db_name, result.detail)
                self.assertTrue(pf.ok)


# ----------------------------------------------------------- SESSION_BUS ---


class SessionBusTests(PreflightTestBase):
    def test_default_bus_path_passes(self):
        env = self.all_pass_env()
        pf = run_preflight(**env)
        result = pf.get(CheckName.SESSION_BUS)
        self.assertIs(result.state, CheckState.PASS)
        self.assertIsNone(result.predicted_exit)
        self.assertTrue(pf.ok)

    def test_missing_bus_fails_with_12(self):
        env = self.all_pass_env()
        os.unlink(self.bus_path_of(env))
        pf = run_preflight(**env)
        result = pf.get(CheckName.SESSION_BUS)
        self.assertIs(result.state, CheckState.FAIL)
        self.assertEqual(result.predicted_exit, 12)
        self.assertFalse(pf.ok)

    def test_dbus_address_unix_path_form(self):
        # The address wins over the default: with the default bus removed
        # only the custom listener can make this PASS.
        env = self.all_pass_env()
        os.unlink(self.bus_path_of(env))
        custom = self.path("custom-bus")
        self.listen(custom)
        pf = run_preflight(
            **env,
            dbus_session_bus_address=f"unix:path={custom};guid=16aa0000000000000000000000000000",
        )
        result = pf.get(CheckName.SESSION_BUS)
        self.assertIs(result.state, CheckState.PASS)

    def test_dbus_address_missing_unix_path_fails_with_12(self):
        env = self.all_pass_env()
        pf = run_preflight(**env, dbus_session_bus_address=f"unix:path={self.path('nope-bus')}")
        result = pf.get(CheckName.SESSION_BUS)
        self.assertIs(result.state, CheckState.FAIL)
        self.assertEqual(result.predicted_exit, 12)

    def test_dbus_address_not_unix_path_falls_back_to_default(self):
        # Only unix:path=... is understood; any other form falls back to
        # <xdg_runtime_dir>/bus (which the baseline provides).
        env = self.all_pass_env()
        pf = run_preflight(**env, dbus_session_bus_address="tcp:host=localhost")
        result = pf.get(CheckName.SESSION_BUS)
        self.assertIs(result.state, CheckState.PASS)

    def test_dbus_address_read_from_environ_when_param_none(self):
        env = self.all_pass_env()
        os.unlink(self.bus_path_of(env))
        custom = self.path("env-bus")
        self.listen(custom)
        with unittest_mock.patch.dict(
            os.environ, {"DBUS_SESSION_BUS_ADDRESS": f"unix:path={custom}"}
        ):
            pf = run_preflight(**env)  # no dbus parameter -> environment
        self.assertIs(pf.get(CheckName.SESSION_BUS).state, CheckState.PASS)


# ------------------------------------------------------ GAMESCOPE_DISPLAY ---


class GamescopeDisplayTests(PreflightTestBase):
    def test_display_passes_and_value_is_surfaced(self):
        # The baseline file carries comments, a blank line, another key
        # and DISPLAY=:1 — parsing must tolerate all of it.
        env = self.all_pass_env()
        pf = run_preflight(**env)
        result = pf.get(CheckName.GAMESCOPE_DISPLAY)
        self.assertIs(result.state, CheckState.PASS)
        self.assertIsNone(result.predicted_exit)
        self.assertEqual(result.display, ":1")
        self.assertEqual(pf.display, ":1")  # Piece 6's --setenv=DISPLAY source
        self.assertTrue(pf.ok)

    def test_empty_file_fails_with_14(self):
        env = self.all_pass_env()
        with open(self.scope_path_of(env), "w", encoding="utf-8") as fh:
            fh.write("")
        pf = run_preflight(**env)
        result = pf.get(CheckName.GAMESCOPE_DISPLAY)
        self.assertIs(result.state, CheckState.FAIL)
        self.assertEqual(result.predicted_exit, 14)
        self.assertIsNone(result.display)
        self.assertFalse(pf.ok)

    def test_malformed_display_fails_with_14(self):
        # A tampered env file must not smuggle option-like values into
        # the child's --setenv=DISPLAY=... argv.
        env = self.all_pass_env()
        with open(self.scope_path_of(env), "w", encoding="utf-8") as fh:
            fh.write("DISPLAY=:0 --evil\n")
        pf = run_preflight(**env)
        result = pf.get(CheckName.GAMESCOPE_DISPLAY)
        self.assertIs(result.state, CheckState.FAIL)
        self.assertEqual(result.predicted_exit, 14)
        self.assertFalse(pf.ok)

    def test_file_without_display_key_fails_with_14(self):
        env = self.all_pass_env()
        with open(self.scope_path_of(env), "w", encoding="utf-8") as fh:
            fh.write("WAYLAND_DISPLAY=wayland-0\nGAMESCOPE_STATE=running\n")
        pf = run_preflight(**env)
        result = pf.get(CheckName.GAMESCOPE_DISPLAY)
        self.assertIs(result.state, CheckState.FAIL)
        self.assertEqual(result.predicted_exit, 14)
        self.assertFalse(pf.ok)

    def test_missing_file_fails_with_14(self):
        env = self.all_pass_env()
        os.unlink(self.scope_path_of(env))
        pf = run_preflight(**env)
        result = pf.get(CheckName.GAMESCOPE_DISPLAY)
        self.assertIs(result.state, CheckState.FAIL)
        self.assertEqual(result.predicted_exit, 14)
        self.assertFalse(pf.ok)


# ------------------------------------------------------------------- DISK ---


class DiskTests(PreflightTestBase):
    def test_spare_constant_is_the_contract_value(self):
        self.assertEqual(APPIMAGE_COPY_SPARE_BYTES, SPARE_BYTES)

    def test_warn_exactly_under_needed(self):
        # Real temp file of known size; free one byte under needed.
        size = 1_000_000
        needed = size + SPARE_BYTES
        env = self.all_pass_env(appimage_size=size, free=needed - 1)
        pf = run_preflight(**env)
        result = pf.get(CheckName.DISK)
        self.assertIs(result.state, CheckState.WARN)  # never FAIL
        self.assertIsNone(result.predicted_exit)
        self.assertEqual(result.free_hint, {"bytes_free": needed - 1, "bytes_needed": needed})
        self.assertTrue(pf.ok)  # WARN never blocks

    def test_pass_at_and_above_needed(self):
        size = 2_000_000
        needed = size + SPARE_BYTES
        for free in (needed, needed + 1):
            with self.subTest(free=free):
                env = self.all_pass_env(appimage_size=size, free=free)
                pf = run_preflight(**env)
                result = pf.get(CheckName.DISK)
                self.assertIs(result.state, CheckState.PASS)
                self.assertEqual(result.free_hint["bytes_needed"], needed)
                self.assertTrue(pf.ok)

    def test_unknown_without_appimage(self):
        # Piece 4 could not resolve an executable AppImage -> needed=None.
        env = self.all_pass_env()
        env["appimage_path"] = None
        pf = run_preflight(**env)
        result = pf.get(CheckName.DISK)
        self.assertIs(result.state, CheckState.UNKNOWN)
        self.assertIsNone(result.predicted_exit)
        self.assertIsNone(result.free_hint["bytes_needed"])
        self.assertIsNotNone(result.free_hint["bytes_free"])
        self.assertTrue(pf.ok)  # UNKNOWN never blocks

    def test_unknown_when_appimage_not_readable(self):
        env = self.all_pass_env()
        env["appimage_path"] = self.path("no-such-file.AppImage")
        pf = run_preflight(**env)
        result = pf.get(CheckName.DISK)
        self.assertIs(result.state, CheckState.UNKNOWN)
        self.assertTrue(pf.ok)


# ------------------------------------------------------- suite semantics ---


class SuiteSemanticsTests(PreflightTestBase):
    def test_results_are_in_check_order(self):
        env = self.all_pass_env()
        pf = run_preflight(**env)
        self.assertEqual(
            [result.name for result in pf.results],
            [
                CheckName.DATA_FOLDER,
                CheckName.SESSION_BUS,
                CheckName.GAMESCOPE_DISPLAY,
                CheckName.DISK,
            ],
        )
        self.assertIsInstance(pf, Preflight)

    def test_warn_only_keeps_ok_true(self):
        size = 1_000_000
        env = self.all_pass_env(appimage_size=size, free=size + SPARE_BYTES - 1)
        pf = run_preflight(**env)
        self.assertIs(pf.get(CheckName.DISK).state, CheckState.WARN)
        self.assertTrue(pf.ok)

    def test_fail_in_any_check_flips_ok_false(self):
        breakers = {
            "data": lambda env: shutil.rmtree(self.data_dir_of(env)),
            "bus": lambda env: os.unlink(self.bus_path_of(env)),
            "gamescope": lambda env: os.unlink(self.scope_path_of(env)),
        }
        for label, break_env in breakers.items():
            with self.subTest(breaker=label):
                env = self.all_pass_env()
                break_env(env)
                pf = run_preflight(**env)
                self.assertFalse(pf.ok)

    def test_one_fail_does_not_stop_the_others(self):
        # Break a, b and c at once: every check must still report, in
        # order, with its own verdict.
        env = self.all_pass_env()
        shutil.rmtree(self.data_dir_of(env))
        os.unlink(self.bus_path_of(env))
        os.unlink(self.scope_path_of(env))
        pf = run_preflight(**env)
        self.assertEqual(len(pf.results), 4)
        self.assertIs(pf.get(CheckName.DATA_FOLDER).state, CheckState.FAIL)
        self.assertEqual(pf.get(CheckName.DATA_FOLDER).predicted_exit, 10)
        self.assertIs(pf.get(CheckName.SESSION_BUS).state, CheckState.FAIL)
        self.assertEqual(pf.get(CheckName.SESSION_BUS).predicted_exit, 12)
        self.assertIs(pf.get(CheckName.GAMESCOPE_DISPLAY).state, CheckState.FAIL)
        self.assertEqual(pf.get(CheckName.GAMESCOPE_DISPLAY).predicted_exit, 14)
        self.assertIs(pf.get(CheckName.DISK).state, CheckState.PASS)
        self.assertFalse(pf.ok)

    def test_broken_disk_usage_is_unknown_not_raise(self):
        env = self.all_pass_env()

        def boom(_path):
            raise RuntimeError("statvfs exploded")

        env["disk_usage"] = boom
        pf = run_preflight(**env)  # must not raise
        self.assertIs(pf.get(CheckName.DISK).state, CheckState.UNKNOWN)
        self.assertTrue(pf.ok)
        self.assertIs(pf.get(CheckName.DATA_FOLDER).state, CheckState.PASS)

    def test_garbage_env_reports_all_four_never_raises(self):
        # Nothing exists anywhere: every check reports (a/b/c FAIL with
        # their codes, DISK UNKNOWN via the real shutil.disk_usage on a
        # missing anchor), and the suite does not raise.
        pf = run_preflight(
            home=self.path("no-home"),
            xdg_runtime_dir=self.path("no-run"),
            uid=1000,
            appimage_path=None,
        )
        self.assertEqual(len(pf.results), 4)
        self.assertEqual(pf.get(CheckName.DATA_FOLDER).predicted_exit, 10)
        self.assertEqual(pf.get(CheckName.SESSION_BUS).predicted_exit, 12)
        self.assertEqual(pf.get(CheckName.GAMESCOPE_DISPLAY).predicted_exit, 14)
        self.assertIs(pf.get(CheckName.DISK).state, CheckState.UNKNOWN)
        self.assertFalse(pf.ok)

    def test_xdg_runtime_dir_derived_from_uid(self):
        # Decky hands the backend no XDG_RUNTIME_DIR: the default comes
        # from /run/user/<uid>. uid 987654 exists nowhere, so the bus and
        # gamescope checks must FAIL against the derived dir.
        env = self.all_pass_env()
        derived = f"/run/user/987654"
        if os.path.isdir(derived):
            self.skipTest(f"{derived} exists on this machine")
        pf = run_preflight(
            home=env["home"],
            xdg_runtime_dir=None,
            uid=987654,
            appimage_path=None,
            disk_usage=env["disk_usage"],
        )
        bus = pf.get(CheckName.SESSION_BUS)
        scope = pf.get(CheckName.GAMESCOPE_DISPLAY)
        self.assertIs(bus.state, CheckState.FAIL)
        self.assertIn("987654", bus.detail)
        self.assertIs(scope.state, CheckState.FAIL)
        self.assertIn("987654", scope.detail)


if __name__ == "__main__":
    unittest.main(verbosity=2)