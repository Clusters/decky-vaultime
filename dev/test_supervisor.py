#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Clusters
#
# DEV TOOL — never ships inside the plugin. Test suite for supervisor.py
# (the Vaultime Game Mode launcher + stopper, Piece 6 / Milestone B).
#
# ANTI-REAL-SYSTEMD: every systemd/systemctl invocation here is
# intercepted — by an injected FakeRunner, or by a translation layer
# that execs a FAKE SCRIPT (a python file in a temp dir, with
# sys.executable prepended) through a REAL asyncio subprocess to prove
# the contract argv reaches a real process intact. No test ever execs a
# real systemd-run/systemctl and never touches the real user systemd:
# make_supervisor() refuses a missing subprocess_runner (so no test can
# fall through to the default real exec), and the translation layer
# refuses any program other than the two contract ones.
#
# Run:  python3 dev/test_supervisor.py
# Exit code 0 = every test PASS, non-zero = at least one FAIL.
# Stdlib unittest only — no pytest, no pip.

import asyncio
import json
import os
import socket
import sys
import tempfile
import unittest
from unittest import mock as unittest_mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (HERE, ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from preflight import CheckName, CheckState  # noqa: E402
from supervisor import (  # noqa: E402
    JOURNAL_HINT,
    UNIT_NAME,
    GameModeSupervisor,
    StartOutcome,
    make_systemd_env,
)

# The contract values, spelled out independently of the module so a
# change to supervisor.py is caught here, not blessed by itself.
UNIT = "vaultime-game-mode"
JOURNAL = "journalctl --user -u vaultime-game-mode"
DATA_RELPATH = os.path.join(".local", "share", "com.vaultime.app")

UID = 1000

# A gamescope-environment file with a DISPLAY (the value preflight
# surfaces for --setenv=DISPLAY=...).
SCOPE_FILE = "# written by gamescope\nDISPLAY=:1\n"

# The fake systemd-run/systemctl script for the REAL-subprocess test:
# logs its argv + the relevant env to a JSON-lines file, then exits
# with a coded value (systemd-run --wait simulation: the unit "ended"
# at once with 0; is-active answers "active"; stop succeeds).
FAKE_TOOL_SCRIPT = """\
import json
import os
import sys

args = sys.argv[1:]
entry = {
    "argv": args,
    "xdg_runtime_dir": os.environ.get("XDG_RUNTIME_DIR"),
    "dbus_session_bus_address": os.environ.get("DBUS_SESSION_BUS_ADDRESS"),
    "appimage_extract_and_run": os.environ.get("APPIMAGE_EXTRACT_AND_RUN"),
}
if args[:2] == ["--user", "stop"]:
    out, code = b"", 0
elif args[:2] == ["--user", "is-active"]:
    out, code = b"active\\n", 0
else:
    out, code = b"", 0
log = os.environ.get("VAULTIME_TEST_ARGV_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")
if out:
    sys.stdout.buffer.write(out)
    sys.stdout.buffer.flush()
sys.exit(code)
"""


def expected_start_argv(appimage, display=":1"):
    """The EXACT contract start argv (list form, never a shell), built
    independently of supervisor.py: order and spelling matter."""
    return [
        "systemd-run",
        "--user",
        f"--unit={UNIT}",
        "--collect",
        "--wait",
        "-p",
        "PartOf=graphical-session.target",
        "-p",
        "KillMode=mixed",
        f"--setenv=DISPLAY={display}",
        "--",
        appimage,
        "--game-mode",
    ]


def wait_summary(code):
    """systemd-run --wait's normal informational stderr, without --quiet.
    The final status is the unit's status, not a systemd-run startup error.
    """
    result = "success" if code == 0 else "exit-code"
    status_name = "SUCCESS" if code == 0 else "FAILURE"
    return (
        f"Running as unit: {UNIT}.service\n"
        f"Finished with result: {result}\n"
        f"Main processes terminated with: code=exited, status={code}/{status_name}\n"
        "Service runtime: 25ms\n"
    ).encode()


# ------------------------------------------------------------- fake runner ---


class _FakeProcess:
    """Minimal ``asyncio.subprocess.Process`` stand-in: only what the
    supervisor's call sites use — ``communicate()`` (start, is-active,
    stop) and ``wait()``. ``delay`` is an optional zero-argument
    callable returning an awaitable (held-open processes)."""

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


class FakeRunner:
    """Injected ``subprocess_runner``: records EVERY ``(*argv,
    **kwargs)`` call (program, argv list, kwargs incl. env) and returns
    a ``_FakeProcess`` built by the per-program script. A call to a
    program with no script is a test bug: it raises (the supervisor
    may swallow it into START_ERROR, but the recorded ``calls`` list
    plus the test's own assertions catch it loudly)."""

    def __init__(self, *, systemd_run=None, systemctl=None):
        self.calls = []
        self._systemd_run = systemd_run
        self._systemctl = systemctl

    async def __call__(self, program, *args, **kwargs):
        self.calls.append({"program": program, "argv": [program, *args], "kwargs": kwargs})
        if program == "systemd-run":
            script = self._systemd_run
        elif program == "systemctl":
            script = self._systemctl
        else:
            raise AssertionError(f"unexpected program in test: {program!r}")
        if script is None:
            raise AssertionError(f"unexpected {program} call in test")
        return script(*args, **kwargs)

    def programs(self):
        return [call["program"] for call in self.calls]


# ------------------------------------------------------------- test base ---


class SupervisorTestBase(unittest.IsolatedAsyncioTestCase):
    """Temp-dir scaffolding + the ANTI-REAL-SYSTEMD guard."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="vaultime-supervisor-")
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

    def path(self, *parts):
        return os.path.join(self.root, *parts)

    # -- fixture builders -----------------------------------------------

    def make_home(self, *, db_name="vaultime.db"):
        """<root>/home with the Vaultime data folder (+ optionally one
        database-looking file inside it)."""
        home = self.path("home")
        data = os.path.join(home, DATA_RELPATH)
        os.makedirs(data, exist_ok=True)
        if db_name is not None:
            with open(os.path.join(data, db_name), "wb"):
                pass  # content is irrelevant: nothing here opens the db
        return home

    def write_launch_json(self, home, path_value, version="0.9.0"):
        """Write launch.json WHOLE, like a Desktop-Mode Vaultime start."""
        lj = os.path.join(home, DATA_RELPATH, "launch.json")
        os.makedirs(os.path.dirname(lj), exist_ok=True)
        with open(lj, "w", encoding="utf-8") as fh:
            json.dump({"path": path_value, "version": version}, fh)
        return lj

    def make_appimage(self):
        """A regular executable file standing in for the real AppImage
        launch.json names. The supervisor never opens it."""
        path = self.path("Vaultime.AppImage")
        with open(path, "wb") as fh:
            fh.write(b"not a real appimage; the supervisor never opens this\n")
        os.chmod(path, 0o755)
        return path

    def listen_bus(self, path):
        """Bind+listen an AF_UNIX socket at path: connectable until
        cleanup. Nothing is ever sent (preflight only connects and
        closes)."""
        if os.path.lexists(path):
            os.unlink(path)  # a previous call in this test already bound one
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(path)
        sock.listen(1)
        self.addCleanup(sock.close)
        return sock

    def make_xdg(self, *, bus=True, gamescope=SCOPE_FILE):
        """<root>/run with (optionally) a listening bus socket at
        <run>/bus and a gamescope-environment file carrying a DISPLAY.
        Returns the xdg dir."""
        xdg = self.path("run")
        os.makedirs(xdg, exist_ok=True)
        if bus:
            self.listen_bus(os.path.join(xdg, "bus"))
        if gamescope is not None:
            with open(os.path.join(xdg, "gamescope-environment"), "w", encoding="utf-8") as fh:
                fh.write(gamescope)
        return xdg

    def supervisor_env(self, xdg, *, poison=True):
        """Base env for the supervisor: the dev/test seam preflight
        probes (XDG_RUNTIME_DIR / DBUS address pointing at the temp
        fixtures) plus the APPIMAGE_EXTRACT_AND_RUN poison that must be
        stripped before the unit."""
        env = {
            "PATH": "/usr/bin",
            "XDG_RUNTIME_DIR": xdg,
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={os.path.join(xdg, 'bus')}",
        }
        if poison:
            env["APPIMAGE_EXTRACT_AND_RUN"] = "1"
        return env

    def all_pass(self):
        """A complete ALL-PASS environment: home with data folder + db,
        executable AppImage, valid launch.json, xdg dir with bus +
        DISPLAY. Returns (home, appimage, env)."""
        home = self.make_home(db_name="vaultime.db")
        appimage = self.make_appimage()
        self.write_launch_json(home, appimage)
        xdg = self.make_xdg(bus=True, gamescope=SCOPE_FILE)
        return home, appimage, self.supervisor_env(xdg)

    # -- the ANTI-REAL-SYSTEMD guard ------------------------------------

    def make_supervisor(self, *, runner, home, env, uid=UID, **kwargs):
        """Build a supervisor with an EXPLICIT subprocess_runner (fake
        or the translation layer). The guard: a test that forgets to
        inject fails HERE, loudly — the default runner (a real exec of
        a real systemd-run/systemctl) is never reached from any test."""
        self.assertIsNotNone(
            runner,
            "tests must inject subprocess_runner — never fall through to "
            "real systemd-run/systemctl",
        )
        return GameModeSupervisor(
            home=home,
            uid=uid,
            env=env,
            subprocess_runner=runner,
            **kwargs,
        )


# ------------------------------------------------------ make_systemd_env ---


class MakeSystemdEnvTests(unittest.TestCase):
    """The pure env builder: overrides from uid, defensive strip,
    everything else kept, base never mutated."""

    def test_overrides_wrong_values_from_uid(self):
        base = {
            "PATH": "/usr/bin",
            "XDG_RUNTIME_DIR": "/wrong/runtime",
            "DBUS_SESSION_BUS_ADDRESS": "tcp:host=localhost",
        }
        env = make_systemd_env(UID, base)
        self.assertEqual(env["XDG_RUNTIME_DIR"], f"/run/user/{UID}")
        self.assertEqual(env["DBUS_SESSION_BUS_ADDRESS"], f"unix:path=/run/user/{UID}/bus")

    def test_inserts_when_base_lacks_them(self):
        # Decky hands the backend NEITHER variable: both must appear.
        env = make_systemd_env(1234, {})
        self.assertEqual(env["XDG_RUNTIME_DIR"], "/run/user/1234")
        self.assertEqual(env["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/run/user/1234/bus")

    def test_strips_appimage_extract_and_run(self):
        env = make_systemd_env(UID, {"APPIMAGE_EXTRACT_AND_RUN": "1", "PATH": "/usr/bin"})
        self.assertNotIn("APPIMAGE_EXTRACT_AND_RUN", env)

    def test_leaves_everything_else(self):
        base = {"PATH": "/usr/bin", "HOME": "/home/deck", "WAYLAND_DISPLAY": "wayland-0"}
        env = make_systemd_env(UID, base)
        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertEqual(env["HOME"], "/home/deck")
        self.assertEqual(env["WAYLAND_DISPLAY"], "wayland-0")

    def test_base_env_not_mutated(self):
        base = {"APPIMAGE_EXTRACT_AND_RUN": "1", "XDG_RUNTIME_DIR": "/wrong"}
        make_systemd_env(UID, base)
        self.assertEqual(base, {"APPIMAGE_EXTRACT_AND_RUN": "1", "XDG_RUNTIME_DIR": "/wrong"})


# --------------------------------------------------- contract constants ---


class ContractConstantTests(unittest.TestCase):
    def test_unit_name_is_the_contract_name(self):
        self.assertEqual(UNIT_NAME, UNIT)

    def test_journal_hint_is_the_contract_hint(self):
        self.assertEqual(JOURNAL_HINT, JOURNAL)


# ------------------------------------------------- exact argv + env gate ---


class StartContractTests(SupervisorTestBase):
    async def test_exact_argv_order_and_spelling(self):
        home, appimage, env = self.all_pass()
        runner = FakeRunner(systemd_run=lambda *a, **kw: _FakeProcess(exit_code=0))
        sup = self.make_supervisor(runner=runner, home=home, env=env)
        result = await sup.start()
        self.assertIs(result.outcome, StartOutcome.STARTED)
        self.assertEqual(len(runner.calls), 1)
        call = runner.calls[0]
        self.assertEqual(call["argv"], expected_start_argv(appimage))

    async def test_child_env_is_fixed_and_stripped(self):
        home, appimage, env = self.all_pass()
        runner = FakeRunner(systemd_run=lambda *a, **kw: _FakeProcess(exit_code=0))
        sup = self.make_supervisor(runner=runner, home=home, env=env)
        await sup.start()
        child_env = runner.calls[0]["kwargs"]["env"]
        # The systemd-run child gets BOTH derived from uid...
        self.assertEqual(child_env["XDG_RUNTIME_DIR"], f"/run/user/{UID}")
        self.assertEqual(child_env["DBUS_SESSION_BUS_ADDRESS"], f"unix:path=/run/user/{UID}/bus")
        # ...and the poison is stripped, never leaking into the unit.
        self.assertNotIn("APPIMAGE_EXTRACT_AND_RUN", child_env)
        # Everything else in the base env is kept.
        self.assertEqual(child_env["PATH"], "/usr/bin")

    async def test_never_a_shell(self):
        home, appimage, env = self.all_pass()
        runner = FakeRunner(systemd_run=lambda *a, **kw: _FakeProcess(exit_code=0))
        sup = self.make_supervisor(runner=runner, home=home, env=env)
        await sup.start()
        for call in runner.calls:
            self.assertNotIn("shell", call["kwargs"])

    async def test_same_fixed_env_reaches_systemctl(self):
        home, appimage, env = self.all_pass()
        runner = FakeRunner(
            systemctl=lambda *a, **kw: _FakeProcess(exit_code=0, stdout=b"active\n")
        )
        sup = self.make_supervisor(runner=runner, home=home, env=env)
        await sup.stop()
        child_env = runner.calls[0]["kwargs"]["env"]
        self.assertEqual(child_env["XDG_RUNTIME_DIR"], f"/run/user/{UID}")
        self.assertNotIn("APPIMAGE_EXTRACT_AND_RUN", child_env)


# ------------------------------------------------------------- gate tests ---


class GateTests(SupervisorTestBase):
    """launch.json + preflight gates: systemd-run is NEVER called when
    a gate refuses."""

    async def test_launch_json_missing(self):
        home = self.make_home(db_name="vaultime.db")  # no launch.json written
        appimage = self.make_appimage()
        xdg = self.make_xdg()
        runner = FakeRunner()  # no scripts: any call is a test bug
        sup = self.make_supervisor(runner=runner, home=home, env=self.supervisor_env(xdg))
        result = await sup.start()
        self.assertIs(result.outcome, StartOutcome.LAUNCH_JSON_NOT_OK)
        self.assertIn("missing", result.detail)
        self.assertEqual(runner.calls, [])

    async def test_launch_json_unparsable(self):
        home = self.make_home(db_name="vaultime.db")
        lj = os.path.join(home, DATA_RELPATH, "launch.json")
        with open(lj, "w", encoding="utf-8") as fh:
            fh.write("{not valid json")
        xdg = self.make_xdg()
        runner = FakeRunner()
        sup = self.make_supervisor(runner=runner, home=home, env=self.supervisor_env(xdg))
        result = await sup.start()
        self.assertIs(result.outcome, StartOutcome.LAUNCH_JSON_NOT_OK)
        self.assertIn("unparsable", result.detail)
        self.assertEqual(runner.calls, [])

    async def test_launch_json_not_executable(self):
        home = self.make_home(db_name="vaultime.db")
        appimage = self.make_appimage()
        os.chmod(appimage, 0o644)  # exists, but not executable by the player
        self.write_launch_json(home, appimage)
        xdg = self.make_xdg()
        runner = FakeRunner()
        sup = self.make_supervisor(runner=runner, home=home, env=self.supervisor_env(xdg))
        result = await sup.start()
        self.assertIs(result.outcome, StartOutcome.LAUNCH_JSON_NOT_OK)
        self.assertIn("not_executable", result.detail)
        self.assertEqual(runner.calls, [])

    async def test_preflight_blocked_data_folder(self):
        # Valid launch.json, but the data folder holds no database-
        # looking file: preflight FAILs data_folder (predicts 10) and
        # systemd-run is NEVER touched.
        home = self.make_home(db_name=None)
        appimage = self.make_appimage()
        self.write_launch_json(home, appimage)
        xdg = self.make_xdg()
        runner = FakeRunner()
        sup = self.make_supervisor(runner=runner, home=home, env=self.supervisor_env(xdg))
        result = await sup.start()
        self.assertIs(result.outcome, StartOutcome.PREFLIGHT_BLOCKED)
        self.assertIn("data_folder", result.blocked_by)
        self.assertEqual(result.blocked_by, ["data_folder"])
        self.assertIsNotNone(result.preflight)
        self.assertFalse(result.preflight.ok)
        failed = result.preflight.get(CheckName.DATA_FOLDER)
        self.assertIs(failed.state, CheckState.FAIL)
        self.assertEqual(failed.predicted_exit, 10)
        self.assertEqual(runner.calls, [])


# ---------------------------------------------------- exit-code mapping ---


class ExitCodeMappingTests(SupervisorTestBase):
    """Every Vaultime exit code -> the exact outcome, exit_code carried,
    journal hint in the detail."""

    EXIT_CASES = [
        (0, StartOutcome.ENDED_OK),
        (1, StartOutcome.FAILED),
        (10, StartOutcome.REFUSED_NO_DATA_FOLDER),
        (11, StartOutcome.REFUSED_DB_RESTORE),
        (12, StartOutcome.REFUSED_NO_SESSION_BUS),
        (13, StartOutcome.ALREADY_COUNTING),
        (14, StartOutcome.REFUSED_WRONG_DISPLAY),
        (15, StartOutcome.RETRY_SOON),
        (42, StartOutcome.UNKNOWN_EXIT),
    ]

    async def test_exit_code_mapping(self):
        for code, expected in self.EXIT_CASES:
            with self.subTest(code=code):
                home, appimage, env = self.all_pass()
                done = asyncio.Event()
                exits = []

                def on_exit(result):
                    exits.append(result)
                    done.set()

                runner = FakeRunner(
                    systemd_run=lambda *a, **kw: _FakeProcess(exit_code=code)
                )
                sup = self.make_supervisor(
                    runner=runner, home=home, env=env, on_exit=on_exit
                )
                started = await sup.start()
                self.assertIs(started.outcome, StartOutcome.STARTED)
                await asyncio.wait_for(done.wait(), timeout=5.0)
                self.assertEqual(len(exits), 1)
                self.assertIs(sup.last_exit.outcome, expected)
                self.assertEqual(sup.last_exit.exit_code, code)
                self.assertIn(JOURNAL_HINT, sup.last_exit.detail)
                self.assertFalse(sup.running)
                if code == 13:
                    # explicitly NOT an error: the running one tracks play
                    self.assertIn("NOT an error", sup.last_exit.detail)
                if code == 42:
                    # UNKNOWN_EXIT carries the number
                    self.assertIn("42", sup.last_exit.detail)

    async def test_wait_summary_on_stderr_preserves_exit_outcomes(self):
        # systemd-run --wait writes its normal runtime/exit summary to
        # stderr even when Vaultime itself exits nonzero. That output must
        # not turn exits 1 and 10-15 (or an unknown exit) into START_ERROR.
        for code, expected in self.EXIT_CASES:
            with self.subTest(code=code):
                home, appimage, env = self.all_pass()
                done = asyncio.Event()

                def on_exit(result):
                    done.set()

                runner = FakeRunner(
                    systemd_run=lambda *a, **kw: _FakeProcess(
                        exit_code=code, stderr=wait_summary(code)
                    )
                )
                sup = self.make_supervisor(
                    runner=runner, home=home, env=env, on_exit=on_exit
                )
                started = await sup.start()
                self.assertIs(started.outcome, StartOutcome.STARTED)
                await asyncio.wait_for(done.wait(), timeout=5.0)
                self.assertIs(sup.last_exit.outcome, expected)
                self.assertEqual(sup.last_exit.exit_code, code)
                self.assertIn(JOURNAL_HINT, sup.last_exit.detail)
                self.assertIsNot(sup.last_exit.outcome, StartOutcome.START_ERROR)

    async def test_wait_signal_summary_keeps_unknown_exit_mapping(self):
        # systemd-run reports a signal as its exception status (255), with
        # the signal name rather than a numeric main-process status.
        home, appimage, env = self.all_pass()
        done = asyncio.Event()
        runner = FakeRunner(
            systemd_run=lambda *a, **kw: _FakeProcess(
                exit_code=255,
                stderr=(
                    b"Running as unit: vaultime-game-mode.service\n"
                    b"Finished with result: signal\n"
                    b"Main processes terminated with: code=killed, status=TERM\n"
                ),
            )
        )
        sup = self.make_supervisor(
            runner=runner, home=home, env=env, on_exit=lambda result: done.set()
        )
        await sup.start()
        await asyncio.wait_for(done.wait(), timeout=5.0)
        self.assertIs(sup.last_exit.outcome, StartOutcome.UNKNOWN_EXIT)
        self.assertEqual(sup.last_exit.exit_code, 255)
        self.assertIn(JOURNAL_HINT, sup.last_exit.detail)

    async def test_started_result_carries_the_preflight(self):
        home, appimage, env = self.all_pass()
        runner = FakeRunner(systemd_run=lambda *a, **kw: _FakeProcess(exit_code=0))
        sup = self.make_supervisor(runner=runner, home=home, env=env)
        result = await sup.start()
        self.assertIsNotNone(result.preflight)
        self.assertTrue(result.preflight.ok)
        self.assertEqual(result.preflight.display, ":1")


# ---------------------------------------------------------- START_ERROR ---


class StartErrorTests(SupervisorTestBase):
    async def test_spawn_oserror_is_start_error_never_raises(self):
        home, appimage, env = self.all_pass()

        def boom(*args, **kwargs):
            raise OSError(2, "No such file or directory: 'systemd-run'")

        runner = FakeRunner(systemd_run=boom)
        sup = self.make_supervisor(runner=runner, home=home, env=env)
        result = await sup.start()  # must NOT raise
        self.assertIs(result.outcome, StartOutcome.START_ERROR)
        self.assertIsNone(result.exit_code)
        self.assertIsNone(sup.last_exit)  # nothing spawned -> no exit task
        self.assertFalse(sup.running)

    async def test_systemd_run_stderr_failure_is_start_error(self):
        # Unit collision / bus unreachable: systemd-run itself fails
        # BEFORE the service exists, its error on stderr. START_ERROR
        # distinctly — the raw code is carried, never reinterpreted as
        # a Vaultime exit code.
        home, appimage, env = self.all_pass()
        done = asyncio.Event()
        exits = []

        def on_exit(result):
            exits.append(result)
            done.set()

        runner = FakeRunner(
            systemd_run=lambda *a, **kw: _FakeProcess(
                exit_code=1,
                stderr=b"Failed to connect to bus: No such file or directory\n",
            )
        )
        sup = self.make_supervisor(runner=runner, home=home, env=env, on_exit=on_exit)
        await sup.start()
        await asyncio.wait_for(done.wait(), timeout=5.0)
        self.assertEqual(len(exits), 1)
        self.assertIs(sup.last_exit.outcome, StartOutcome.START_ERROR)
        self.assertEqual(sup.last_exit.exit_code, 1)
        self.assertIn("Failed to connect to bus", sup.last_exit.detail)
        # No Vaultime log behind a systemd-run-level failure: no journal
        # hint.
        self.assertNotIn(JOURNAL_HINT, sup.last_exit.detail)

    async def test_wait_summary_with_a_different_status_is_start_error(self):
        # A summary is evidence only when its status matches the return
        # code. This models a unit that failed before executing Vaultime
        # (for example, ExecStart status 203), not Vaultime exit 1.
        home, appimage, env = self.all_pass()
        done = asyncio.Event()
        runner = FakeRunner(
            systemd_run=lambda *a, **kw: _FakeProcess(
                exit_code=1,
                stderr=(
                    b"Running as unit: vaultime-game-mode.service\n"
                    b"Finished with result: exit-code\n"
                    b"Main processes terminated with: code=exited, status=203/EXEC\n"
                ),
            )
        )
        sup = self.make_supervisor(
            runner=runner, home=home, env=env, on_exit=lambda result: done.set()
        )
        await sup.start()
        await asyncio.wait_for(done.wait(), timeout=5.0)
        self.assertIs(sup.last_exit.outcome, StartOutcome.START_ERROR)
        self.assertEqual(sup.last_exit.exit_code, 1)
        self.assertIn("Main processes terminated", sup.last_exit.detail)
        self.assertNotIn(JOURNAL_HINT, sup.last_exit.detail)

    async def test_systemd_exec_status_is_start_error_even_when_propagated(self):
        # systemd-run propagates 203 for an ExecStart setup failure. The
        # numeric summary matches, but 200-254 are systemd setup statuses,
        # not Vaultime exit codes; do not invent an UNKNOWN_EXIT for them.
        home, appimage, env = self.all_pass()
        done = asyncio.Event()
        runner = FakeRunner(
            systemd_run=lambda *a, **kw: _FakeProcess(
                exit_code=203,
                stderr=(
                    b"Running as unit: vaultime-game-mode.service\n"
                    b"Finished with result: exit-code\n"
                    b"Main processes terminated with: code=exited, status=203/EXEC\n"
                ),
            )
        )
        sup = self.make_supervisor(
            runner=runner, home=home, env=env, on_exit=lambda result: done.set()
        )
        await sup.start()
        await asyncio.wait_for(done.wait(), timeout=5.0)
        self.assertIs(sup.last_exit.outcome, StartOutcome.START_ERROR)
        self.assertEqual(sup.last_exit.exit_code, 203)
        self.assertNotIn(JOURNAL_HINT, sup.last_exit.detail)


# ----------------------------------------------------------- single-flight ---


class SingleFlightTests(SupervisorTestBase):
    async def test_second_start_while_unit_task_in_flight(self):
        home, appimage, env = self.all_pass()
        release = asyncio.Event()
        done = asyncio.Event()

        def on_exit(result):
            done.set()

        # The fake systemd-run holds open until released.
        runner = FakeRunner(
            systemd_run=lambda *a, **kw: _FakeProcess(delay=release.wait, exit_code=0)
        )
        sup = self.make_supervisor(runner=runner, home=home, env=env, on_exit=on_exit)

        first = await sup.start()
        self.assertIs(first.outcome, StartOutcome.STARTED)
        self.assertTrue(sup.running)

        second = await sup.start()
        self.assertIs(second.outcome, StartOutcome.ALREADY_RUNNING)
        # Exactly ONE systemd-run: no second unit, ever.
        run_calls = [call for call in runner.calls if call["program"] == "systemd-run"]
        self.assertEqual(len(run_calls), 1)

        # Let the held unit end; the exit result arrives.
        release.set()
        await asyncio.wait_for(done.wait(), timeout=5.0)
        self.assertIs(sup.last_exit.outcome, StartOutcome.ENDED_OK)
        self.assertFalse(sup.running)

        # After the unit ended, a new start is allowed again.
        third = await sup.start()
        self.assertIs(third.outcome, StartOutcome.STARTED)

    async def test_successful_restart_clears_stale_failure_and_retry_guidance(self):
        for first_code, first_outcome in (
            (1, StartOutcome.FAILED),
            (15, StartOutcome.RETRY_SOON),
        ):
            with self.subTest(first_code=first_code):
                home, appimage, env = self.all_pass()
                done = asyncio.Event()
                release_second = asyncio.Event()
                processes = [
                    _FakeProcess(exit_code=first_code),
                    _FakeProcess(delay=release_second.wait, exit_code=0),
                ]

                def on_exit(result):
                    done.set()

                runner = FakeRunner(
                    systemd_run=lambda *a, **kw: processes.pop(0)
                )
                sup = self.make_supervisor(
                    runner=runner, home=home, env=env, on_exit=on_exit
                )
                await sup.start()
                await asyncio.wait_for(done.wait(), timeout=5.0)
                self.assertIs(sup.last_exit.outcome, first_outcome)

                done.clear()
                second = await sup.start()
                self.assertIs(second.outcome, StartOutcome.STARTED)
                # The new run is in flight, but the old run's advice must
                # not remain visible while it is starting.
                self.assertIsNone(sup.last_exit)

                release_second.set()
                await asyncio.wait_for(done.wait(), timeout=5.0)
                self.assertIs(sup.last_exit.outcome, StartOutcome.ENDED_OK)


# ----------------------------------------------------------------- stop ---


class StopTests(SupervisorTestBase):
    async def test_stop_exit_zero_is_stopped(self):
        home, appimage, env = self.all_pass()
        runner = FakeRunner(systemctl=lambda *a, **kw: _FakeProcess(exit_code=0))
        sup = self.make_supervisor(runner=runner, home=home, env=env)
        result = await sup.stop()
        self.assertIs(result.outcome, StartOutcome.STOPPED)
        self.assertEqual(runner.calls[0]["argv"], ["systemctl", "--user", "stop", UNIT])

    async def test_stop_inactive_unit_success_is_stopped(self):
        # An already inactive but still loaded unit is a successful no-op.
        home, appimage, env = self.all_pass()
        runner = FakeRunner(systemctl=lambda *a, **kw: _FakeProcess(exit_code=0))
        sup = self.make_supervisor(runner=runner, home=home, env=env)
        result = await sup.stop()
        self.assertIs(result.outcome, StartOutcome.STOPPED)

    async def test_stop_not_loaded_unit_is_not_running_never_errors(self):
        # Stopping an INACTIVE transient unit is NOT an error for us:
        # systemctl's normal "not loaded" diagnostic -> NOT_RUNNING.
        home, appimage, env = self.all_pass()
        runner = FakeRunner(
            systemctl=lambda *a, **kw: _FakeProcess(
                exit_code=5,
                stderr=(
                    b"Failed to stop vaultime-game-mode.service: "
                    b"Unit vaultime-game-mode.service not loaded.\n"
                ),
            )
        )
        sup = self.make_supervisor(runner=runner, home=home, env=env)
        result = await sup.stop()  # must NOT raise
        self.assertIs(result.outcome, StartOutcome.NOT_RUNNING)
        self.assertIn("5", result.detail)  # detail-carrying

    async def test_stop_not_loaded_exit_five_without_stderr_is_not_running(self):
        # Keep compatibility with systemd builds/fakes that only carry the
        # well-known not-loaded exit status.
        home, appimage, env = self.all_pass()
        runner = FakeRunner(systemctl=lambda *a, **kw: _FakeProcess(exit_code=5))
        sup = self.make_supervisor(runner=runner, home=home, env=env)
        result = await sup.stop()
        self.assertIs(result.outcome, StartOutcome.NOT_RUNNING)

    async def test_stop_genuine_failures_are_visible_stop_errors(self):
        cases = (
            (1, b"Failed to connect to bus: No such file or directory\n", "bus"),
            (1, b"Failed to stop unit: Access denied\n", "Access denied"),
            (5, b"Failed to connect to bus: Connection refused\n", "Connection refused"),
            (1, b"", "exit 1"),
        )
        for code, stderr, expected_detail in cases:
            with self.subTest(code=code, stderr=stderr):
                home, appimage, env = self.all_pass()
                runner = FakeRunner(
                    systemctl=lambda *a, **kw: _FakeProcess(exit_code=code, stderr=stderr)
                )
                sup = self.make_supervisor(runner=runner, home=home, env=env)
                result = await sup.stop()  # must NOT raise
                self.assertIs(result.outcome, StartOutcome.STOP_ERROR)
                self.assertIn(expected_detail, result.detail)
                self.assertIsNone(result.exit_code)

    async def test_stop_runner_error_never_raises(self):
        home, appimage, env = self.all_pass()

        def boom(*args, **kwargs):
            raise OSError(2, "No such file or directory: 'systemctl'")

        runner = FakeRunner(systemctl=boom)
        sup = self.make_supervisor(runner=runner, home=home, env=env)
        result = await sup.stop()  # must NOT raise
        self.assertIs(result.outcome, StartOutcome.STOP_ERROR)
        self.assertIn("systemctl", result.detail)


# ----------------------------------------------------------- unit_active ---


class UnitActiveTests(SupervisorTestBase):
    """Piece 7's orphan adoption builds on this."""

    async def test_active(self):
        home, appimage, env = self.all_pass()
        runner = FakeRunner(
            systemctl=lambda *a, **kw: _FakeProcess(exit_code=0, stdout=b"active\n")
        )
        sup = self.make_supervisor(runner=runner, home=home, env=env)
        self.assertTrue(await sup.unit_active())
        self.assertEqual(runner.calls[0]["argv"], ["systemctl", "--user", "is-active", UNIT])

    async def test_inactive(self):
        home, appimage, env = self.all_pass()
        runner = FakeRunner(
            systemctl=lambda *a, **kw: _FakeProcess(exit_code=3, stdout=b"inactive\n")
        )
        sup = self.make_supervisor(runner=runner, home=home, env=env)
        self.assertFalse(await sup.unit_active())

    async def test_not_loaded(self):
        home, appimage, env = self.all_pass()
        runner = FakeRunner(
            systemctl=lambda *a, **kw: _FakeProcess(exit_code=4, stdout=b"unknown\n")
        )
        sup = self.make_supervisor(runner=runner, home=home, env=env)
        self.assertFalse(await sup.unit_active())

    async def test_runner_error_is_false_never_raises(self):
        home, appimage, env = self.all_pass()

        def boom(*args, **kwargs):
            raise OSError(2, "No such file or directory: 'systemctl'")

        runner = FakeRunner(systemctl=boom)
        sup = self.make_supervisor(runner=runner, home=home, env=env)
        self.assertFalse(await sup.unit_active())  # must NOT raise


# ------------------------------------------- real subprocess (fake script) ---


class AntiRealSystemdGuardTests(SupervisorTestBase):
    async def test_make_supervisor_refuses_a_missing_runner(self):
        # The guard itself, verified: a supervisor under test must get
        # an EXPLICIT runner — one that would fall through to the
        # default (a real exec of a real systemd-run/systemctl) fails
        # at construction, loudly.
        home, appimage, env = self.all_pass()
        with self.assertRaises(AssertionError):
            self.make_supervisor(runner=None, home=home, env=env)


class RealSubprocessTests(SupervisorTestBase):
    """ONE start()/stop()/is-active through a REAL asyncio subprocess:
    the fake systemd-run/systemctl SCRIPT (a python file in a temp dir)
    with ``sys.executable`` prepended by the translation runner. Proves
    the contract argv + fixed env reach a real process intact. NEVER
    touches the real user systemd: the translation layer refuses any
    program other than systemd-run/systemctl, and execs only the
    script — never through a shell."""

    async def test_argv_and_env_reach_a_real_process(self):
        home, appimage, env = self.all_pass()
        argv_log = self.path("argv-log.jsonl")
        script_path = self.path("fake-tool.py")
        with open(script_path, "w", encoding="utf-8") as fh:
            fh.write(FAKE_TOOL_SCRIPT)

        def translation_runner(*argv, **kwargs):
            program = argv[0]
            # GUARD: only the two contract programs, always exec'd as
            # the fake script — the real systemd-run/systemctl is never
            # touched, and never through a shell.
            self.assertIn(program, ("systemd-run", "systemctl"))
            self.assertNotIn("shell", kwargs)
            child_env = dict(kwargs.get("env") or {})
            child_env["VAULTIME_TEST_ARGV_LOG"] = argv_log
            kwargs["env"] = child_env
            return asyncio.create_subprocess_exec(
                sys.executable, script_path, *argv[1:], **kwargs
            )

        done = asyncio.Event()
        exits = []

        def on_exit(result):
            exits.append(result)
            done.set()

        sup = self.make_supervisor(
            runner=translation_runner, home=home, env=env, on_exit=on_exit
        )

        # -- start: the exact contract argv must arrive intact -----------
        started = await sup.start()
        self.assertIs(started.outcome, StartOutcome.STARTED)
        await asyncio.wait_for(done.wait(), timeout=10.0)
        self.assertEqual(len(exits), 1)
        self.assertIs(sup.last_exit.outcome, StartOutcome.ENDED_OK)

        # -- stop + is-active ---------------------------------------------
        stopped = await sup.stop()
        self.assertIs(stopped.outcome, StartOutcome.STOPPED)
        self.assertTrue(await sup.unit_active())

        # -- what the real process actually saw ---------------------------
        entries = []
        with open(argv_log, "r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    entries.append(json.loads(line))
        self.assertEqual(len(entries), 3)
        start_entry, stop_entry, active_entry = entries
        # The script's argv is the contract argv MINUS the program token:
        # the translation layer swapped "systemd-run"/"systemctl" for
        # sys.executable + the script, so everything from "--user" on
        # must have arrived intact, in order, spelled exactly.
        self.assertEqual(start_entry["argv"], expected_start_argv(appimage)[1:])
        # The fixed env reached the real process too: both derived from
        # uid, the poison stripped.
        self.assertEqual(start_entry["xdg_runtime_dir"], f"/run/user/{UID}")
        self.assertEqual(
            start_entry["dbus_session_bus_address"], f"unix:path=/run/user/{UID}/bus"
        )
        self.assertIsNone(start_entry["appimage_extract_and_run"])
        self.assertEqual(stop_entry["argv"], ["--user", "stop", UNIT])
        self.assertEqual(active_entry["argv"], ["--user", "is-active", UNIT])


if __name__ == "__main__":
    unittest.main(verbosity=2)