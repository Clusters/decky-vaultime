#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Clusters
#
# DEV TOOL — never ships inside the plugin. Test suite for state_hub.py +
# main.py's Decky glue (the backend<->frontend surface, Piece 8 /
# Milestone C): the hub wires the status poller, the launch.json watcher
# and the supervisor into ONE snapshot + change events — end-to-end
# against the REAL dev mock on /tmp sockets, and through a fake
# subprocess_runner for the systemd side. The main.py part covers the
# live-verified Decky surface: public-method callables + coroutine emit.
#
# ANTI-REAL-SYSTEMD: every systemd/systemctl invocation here goes through
# an injected dispatching DispatchRunner — no test ever execs a real
# systemd-run/systemctl and never touches the real user systemd. (The one
# default-supervisor test builds the hub's own supervisor but never calls
# it — no real subprocess can start from it.)
#
# Run:  python3 dev/test_state_hub.py
# Exit code 0 = every test PASS, non-zero = at least one FAIL.
# Stdlib unittest only — no pytest, no pip.

import asyncio
import importlib.util
import json
import logging
import os
import signal
import socket
import sys
import tempfile
import time
import unittest
from unittest import mock as unittest_mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
MOCK_PATH = os.path.join(HERE, "mock_vaultime.py")
for _p in (HERE, ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from autostart import GameModeSession  # noqa: E402
from plugin_state import PluginStateStore  # noqa: E402
from state_hub import (  # noqa: E402
    CALLABLE_ACK_NOTIFICATION,
    CALLABLE_GET_NOTIFICATIONS,
    CALLABLE_GET_STATE,
    CALLABLE_SET_AUTOSTART,
    CALLABLE_START,
    CALLABLE_STOP,
    EVENT_NOTIFICATION,
    EVENT_STATE_CHANGED,
    EVENT_STATUS_CHANGED,
    StateHub,
)
from supervisor import (  # noqa: E402
    GameModeSupervisor,
    StartOutcome,
    SupervisorResult,
)
from mock_vaultime import FIXTURES, MOCK_VERSION, RECENT_DAYS  # noqa: E402

# The contract values, spelled out independently of the modules so a
# change is caught here, not blessed by itself.
UID = 1000
DATA_RELPATH = os.path.join(".local", "share", "com.vaultime.app")

# A gamescope-environment file with a DISPLAY (the value preflight
# surfaces for --setenv=DISPLAY=...).
SCOPE_FILE = "# written by gamescope\nDISPLAY=:1\n"


# ------------------------------------------------------------- fakes ---


class Recorder:
    """The injected emit(event_name, payload): collects into a list."""

    def __init__(self):
        self.events = []  # (event_name, payload)

    def __call__(self, event_name, payload):
        self.events.append((event_name, payload))

    def names(self):
        return [name for name, _ in self.events]

    def count(self, event_name):
        return self.names().count(event_name)

    def payloads(self, event_name):
        return [payload for name, payload in self.events if name == event_name]


class FakeProc:
    """Minimal ``asyncio.subprocess.Process`` stand-in: only what the
    hub's call sites use — ``communicate()`` (start, is-active, show,
    stop) and ``wait()``. ``delay`` is an optional zero-argument callable
    returning an awaitable (held-open process: the unit still runs)."""

    def __init__(self, *, exit_code=0, stdout=b"", delay=None):
        self._exit_code = exit_code
        self._stdout = stdout
        self._delay = delay
        self.returncode = None

    async def _settle(self):
        if self._delay is not None:
            await self._delay()
        self.returncode = self._exit_code

    async def communicate(self):
        await self._settle()
        return (self._stdout, b"")

    async def wait(self):
        await self._settle()
        return self._exit_code


class DispatchRunner:
    """Injected ``subprocess_runner``: dispatches every call by program
    (+ systemctl subcommand) to a registered handler and records EVERY
    ``(*argv, **kwargs)`` call. An unregistered call is a test bug: it
    raises (the hub may swallow it into a result, but the recorded calls
    plus the test's own assertions catch it loudly). NEVER touches the
    real systemd. Handlers are a DICT keyed by the real key ("run",
    "stop", "is-active", "wait", "show" — the subcommands carry hyphens,
    which is why they cannot be keyword arguments)."""

    def __init__(self, handlers=None):
        self.calls = []
        self._handlers = dict(handlers or {})

    async def __call__(self, program, *args, **kwargs):
        self.calls.append({"program": program, "argv": [program, *args]})
        if program == "systemd-run":
            key = "run"
        elif program == "systemctl":
            sub = args[1] if len(args) > 1 else ""  # after --user
            key = sub
        else:
            raise AssertionError(f"unexpected program in test: {program!r}")
        handler = self._handlers.get(key)
        if handler is None:
            raise AssertionError(f"unexpected {program} call in test: {args!r}")
        return handler(*args, **kwargs)


# ------------------------------------------------------- mock management ---


async def spawn_mock(root, *args):
    """Start dev/mock_vaultime.py on <root>/run/game-mode.sock and wait
    until the socket file exists. Returns (proc, sock_path)."""
    sock = os.path.join(root, "run", "game-mode.sock")
    proc = await asyncio.create_subprocess_exec(
        sys.executable, MOCK_PATH, "--socket", sock, *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    deadline = time.monotonic() + 10
    while not os.path.lexists(sock):
        if proc.returncode is not None:
            err = (await proc.stderr.read()).decode(errors="replace")
            raise RuntimeError(f"mock exited during start: {err}")
        if time.monotonic() > deadline:
            proc.kill()
            raise RuntimeError("mock did not create the socket within 10 s")
        await asyncio.sleep(0.02)
    return proc, sock


async def stop_mock(proc):
    """SIGINT the mock like Ctrl-C; kill it if it does not exit in time."""
    if proc.returncode is None:
        try:
            proc.send_signal(signal.SIGINT)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()


def expected_status_dict(fixture_name):
    """The nested status dict the mock answers with, built here
    independently of state_hub (the contract, not the module's output)."""
    fixture = FIXTURES[fixture_name]
    return {
        "version": MOCK_VERSION,
        "running": [dict(game) for game in fixture["running"]],
        "played_today_ms": fixture["played_today_ms"],
        "played_recent_ms": fixture["played_recent_ms"],
        "recent_days": RECENT_DAYS,
        "key_waits": fixture["key_waits"],
    }


# ------------------------------------------------------------- test base ---


class StateHubTestBase(unittest.IsolatedAsyncioTestCase):
    """Temp-dir scaffolding + the ANTI-REAL-SYSTEMD guard."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="vaultime-statehub-")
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
        self.recorder = Recorder()

    def path(self, *parts):
        return os.path.join(self.root, *parts)

    async def wait_until(self, predicate, timeout_s, context):
        """Poll `predicate` until true; fail with `context` on timeout."""
        deadline = time.monotonic() + timeout_s
        while not predicate():
            if time.monotonic() > deadline:
                self.fail(f"timed out after {timeout_s:g} s; {context}")
            await asyncio.sleep(0.02)

    # -- fixture builders (mirrors of the supervisor/orphan-guard suites) --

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
        launch.json names. No test ever opens it."""
        path = self.path("Vaultime.AppImage")
        with open(path, "wb") as fh:
            fh.write(b"not a real appimage; the hub tests never open this\n")
        os.chmod(path, 0o755)
        return path

    def listen_bus(self, path):
        """Bind+listen an AF_UNIX socket at path: connectable until
        cleanup. Nothing is ever sent (preflight only connects and
        closes)."""
        if os.path.lexists(path):
            os.unlink(path)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(path)
        sock.listen(1)
        self.addCleanup(sock.close)
        return sock

    def make_xdg(self, *, bus=True, gamescope=SCOPE_FILE):
        """<root>/run with (optionally) a listening bus socket at
        <run>/bus and a gamescope-environment file carrying a DISPLAY."""
        xdg = self.path("run")
        os.makedirs(xdg, exist_ok=True)
        if bus:
            self.listen_bus(os.path.join(xdg, "bus"))
        if gamescope is not None:
            with open(os.path.join(xdg, "gamescope-environment"), "w", encoding="utf-8") as fh:
                fh.write(gamescope)
        return xdg

    def supervisor_env(self, xdg):
        """Base env for the supervisor: the dev/test seam preflight
        probes (XDG_RUNTIME_DIR / DBUS address pointing at the temp
        fixtures)."""
        return {
            "PATH": "/usr/bin",
            "XDG_RUNTIME_DIR": xdg,
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={os.path.join(xdg, 'bus')}",
        }

    def all_pass_env(self):
        """A complete ALL-PASS environment: home with data folder + db,
        executable AppImage, valid launch.json, xdg dir with bus +
        DISPLAY. Returns (home, appimage, env)."""
        home = self.make_home(db_name="vaultime.db")
        appimage = self.make_appimage()
        self.write_launch_json(home, appimage)
        xdg = self.make_xdg()
        return home, appimage, self.supervisor_env(xdg)

    # -- the ANTI-REAL-SYSTEMD guard ------------------------------------

    def make_supervisor(self, *, runner, home, env, **kwargs):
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
            home=home, uid=UID, env=env, subprocess_runner=runner, **kwargs
        )

    def make_hub(self, *, home, supervisor, sock_path=None, **kwargs):
        """Build the hub around an injected supervisor + recorder; fast
        loops; a socket path that does not exist unless a test passes
        one (a CONNECT_ERROR streak is fine for the non-mock tests)."""
        kwargs.setdefault("poller_interval_s", 0.15)
        kwargs.setdefault("watcher_interval_s", 0.15)
        return StateHub(
            home=home,
            uid=UID,
            status_socket_path=(
                sock_path if sock_path is not None else self.path("nope.sock")
            ),
            supervisor=supervisor,
            emit=self.recorder,
            **kwargs,
        )


# ------------------------------------------- end-to-end vs the real mock ---


class EndToEndMockTests(StateHubTestBase):
    """The hub against the REAL mock: the snapshot carries the fixture's
    nested status dict EXACTLY (title/runtime_ms/active_ms/idle_ms, ms
    raw), the whole snapshot is JSON-serializable, status_changed fires
    with that payload, and the --sequence mock yields >=2 distinct
    status_changed payloads."""

    async def test_snapshot_status_matches_fixture_exactly(self):
        proc, sock = await spawn_mock(self.root, "--fixture", "one_game")
        home = self.make_home()
        sup = self.make_supervisor(
            runner=DispatchRunner(), home=home, env={"PATH": "/usr/bin"}
        )
        hub = self.make_hub(home=home, supervisor=sup, sock_path=sock)
        try:
            await hub.start_tasks()
            await self.wait_until(
                lambda: hub.get_state()["status"] is not None,
                10,
                f"events: {self.recorder.names()}",
            )
            state = hub.get_state()
            expected = expected_status_dict("one_game")
            self.assertEqual(state["status"], expected)
            # The running entry keeps every contract field, ms raw.
            self.assertEqual(state["status"]["running"][0]["title"], "Celeste")
            # The WHOLE snapshot is JSON-serializable (the RPC contract).
            json.dumps(state)
            # status_changed fired with exactly that payload.
            payloads = self.recorder.payloads(EVENT_STATUS_CHANGED)
            self.assertTrue(payloads, "no status_changed fired")
            self.assertEqual(payloads[0], {"status": expected})
        finally:
            await hub.stop_tasks()
            await stop_mock(proc)

    async def test_sequence_mock_yields_distinct_status_events(self):
        proc, sock = await spawn_mock(self.root, "--sequence", "--interval", "1")
        home = self.make_home()
        sup = self.make_supervisor(
            runner=DispatchRunner(), home=home, env={"PATH": "/usr/bin"}
        )
        hub = self.make_hub(home=home, supervisor=sup, sock_path=sock)
        try:
            await hub.start_tasks()

            def distinct_payloads():
                seen = {
                    json.dumps(p, sort_keys=True)
                    for p in self.recorder.payloads(EVENT_STATUS_CHANGED)
                }
                return len(seen) >= 2

            await self.wait_until(
                distinct_payloads,
                15,
                f"status payloads: {self.recorder.payloads(EVENT_STATUS_CHANGED)}",
            )
        finally:
            await hub.stop_tasks()
            await stop_mock(proc)


# ------------------------------------------------------------ setup slice ---


class SetupSliceTests(StateHubTestBase):
    """launch.json missing -> setup.state "missing"; a valid + executable
    target flips it to "ok" with version/path; state_changed fires for
    the flip."""

    async def test_missing_then_flip_to_ok(self):
        home = self.make_home()  # data folder, NO launch.json
        sup = self.make_supervisor(
            runner=DispatchRunner(), home=home, env={"PATH": "/usr/bin"}
        )
        hub = self.make_hub(home=home, supervisor=sup)
        try:
            await hub.start_tasks()
            await self.wait_until(
                lambda: hub.get_state()["setup"]["state"] == "missing",
                10,
                f"setup never settled: {hub.get_state()['setup']}",
            )
            state = hub.get_state()
            self.assertIsNone(state["setup"]["version"])
            self.assertIsNone(state["setup"]["path"])

            count_before = self.recorder.count(EVENT_STATE_CHANGED)
            appimage = self.make_appimage()
            self.write_launch_json(home, appimage)

            await self.wait_until(
                lambda: hub.get_state()["setup"]["state"] == "ok",
                10,
                f"setup never flipped: {hub.get_state()['setup']}",
            )
            state = hub.get_state()
            self.assertEqual(state["setup"]["version"], "0.9.0")
            self.assertEqual(state["setup"]["path"], appimage)
            # state_changed fired for the flip: at least one new event,
            # and one of them carries setup.state == "ok".
            self.assertGreater(
                self.recorder.count(EVENT_STATE_CHANGED), count_before
            )
            ok_payloads = [
                p
                for p in self.recorder.payloads(EVENT_STATE_CHANGED)
                if p["setup"]["state"] == "ok"
            ]
            self.assertTrue(ok_payloads)
        finally:
            await hub.stop_tasks()


# --------------------------------------------------------- supervisor glue ---


class SupervisorGlueTests(StateHubTestBase):
    """call_start/call_stop through the hub with a fake runner: results
    come back as plain dicts, the snapshot tracks the unit, the unit's
    exit fires state_changed (exactly once), and the exit advice rides
    in the snapshot."""

    async def test_start_exit_13_and_stop_not_running(self):
        home, appimage, env = self.all_pass_env()
        release = asyncio.Event()
        runner = DispatchRunner({
            # The unit "runs" until released, then ends with 13
            # (another Vaultime is already counting).
            "run": lambda *a, **kw: FakeProc(delay=release.wait, exit_code=13),
            "stop": lambda *a, **kw: FakeProc(exit_code=5),
        })
        sup = self.make_supervisor(runner=runner, home=home, env=env)
        hub = self.make_hub(home=home, supervisor=sup)
        try:
            # The production lifecycle: the loops run (the per-tick
            # reconciliation is what surfaces a unit exit for an injected
            # supervisor the hub did not wire).
            await hub.start_tasks()

            # -- happy start: the result dict + the snapshot --------------
            result = await hub.call_start()
            self.assertEqual(result["outcome"], "started")
            self.assertIsNone(result["exit_code"])
            self.assertEqual(result["blocked_by"], [])
            state = hub.get_state()
            self.assertTrue(state["unit"]["running"])
            self.assertFalse(state["unit"]["adopted"])
            self.assertIsNone(state["unit"]["last_exit"])
            self.assertGreater(self.recorder.count(EVENT_STATE_CHANGED), 0)

            # -- the unit ends with 13: already counting ------------------
            release.set()
            await self.wait_until(
                lambda: hub.get_state()["unit"]["last_exit"] is not None,
                10,
                f"events: {self.recorder.names()}",
            )
            state = hub.get_state()
            self.assertEqual(state["unit"]["last_exit"]["outcome"], "already_counting")
            self.assertEqual(state["unit"]["last_exit"]["exit_code"], 13)
            self.assertIn("never start a second", state["advice"])
            self.assertFalse(state["unit"]["running"])

            # state_changed fired for the exit: one payload carrying the
            # exit result...
            await self.wait_until(
                lambda: any(
                    p["unit"]["last_exit"] is not None
                    and p["unit"]["last_exit"]["outcome"] == "already_counting"
                    for p in self.recorder.payloads(EVENT_STATE_CHANGED)
                ),
                10,
                "no state_changed for the exit",
            )
            # ...and exactly once: identical ticks must not re-fire it.
            count_at_exit = self.recorder.count(EVENT_STATE_CHANGED)
            await asyncio.sleep(0.5)
            self.assertEqual(
                self.recorder.count(EVENT_STATE_CHANGED), count_at_exit
            )

            # -- stop: the inactive unit maps to not_running --------------
            count_before = self.recorder.count(EVENT_STATE_CHANGED)
            stopped = await hub.call_stop()
            self.assertEqual(stopped["outcome"], "not_running")
            self.assertIn("5", stopped["detail"])
            self.assertGreater(self.recorder.count(EVENT_STATE_CHANGED), count_before)
        finally:
            await hub.stop_tasks()

    async def test_stop_failure_is_a_visible_rpc_result(self):
        home, appimage, env = self.all_pass_env()

        def bus_down(*args, **kwargs):
            raise OSError("Failed to connect to bus")

        runner = DispatchRunner({"stop": bus_down})
        sup = self.make_supervisor(runner=runner, home=home, env=env)
        hub = self.make_hub(home=home, supervisor=sup)
        try:
            result = await hub.call_stop()  # never raises
            self.assertEqual(result["outcome"], "stop_error")
            self.assertIn("Failed to connect to bus", result["detail"])
            self.assertIsNone(result["exit_code"])
        finally:
            await hub.stop_tasks()


# ------------------------------------------------------ preflight slice ---


class PreflightSliceTests(StateHubTestBase):
    """The preflight ride: a blocked start returns preflight_blocked and
    the FAILed check (predicted exit 10) shows up in the snapshot."""

    async def test_blocked_start_rides_in_the_snapshot(self):
        # Valid launch.json, but the data folder holds no database-
        # looking file: preflight FAILs data_folder (predicts 10), the
        # start is blocked, and systemd-run is NEVER touched.
        home = self.make_home(db_name=None)
        appimage = self.make_appimage()
        self.write_launch_json(home, appimage)
        xdg = self.make_xdg()
        runner = DispatchRunner()  # no handlers: any spawn is a test bug
        sup = self.make_supervisor(
            runner=runner, home=home, env=self.supervisor_env(xdg)
        )
        hub = self.make_hub(home=home, supervisor=sup)
        try:
            result = await hub.call_start()
            self.assertEqual(result["outcome"], "preflight_blocked")
            self.assertEqual(result["blocked_by"], ["data_folder"])
            self.assertEqual(runner.calls, [])
            state = hub.get_state()
            pf = state["preflight"]
            self.assertIsNotNone(pf)
            self.assertFalse(pf["ok"])
            failed = [r for r in pf["results"] if r["name"] == "data_folder"]
            self.assertEqual(len(failed), 1)
            self.assertEqual(failed[0]["state"], "fail")
            self.assertEqual(failed[0]["predicted_exit"], 10)
            self.assertFalse(state["unit"]["running"])
            # state_changed fired for the blocked start.
            self.assertGreater(self.recorder.count(EVENT_STATE_CHANGED), 0)
        finally:
            await hub.stop_tasks()


# --------------------------------------------------------------- on_load ---


class OnLoadTests(StateHubTestBase):
    """on_load adopts an active orphan: the snapshot's load slice says
    adopted, unit.adopted is true, state_changed fires."""

    async def test_adopt_active_orphan(self):
        release = asyncio.Event()
        runner = DispatchRunner({
            "is-active": lambda *a, **kw: FakeProc(exit_code=0, stdout=b"active\n"),
            # The adopted unit is STILL counting: wait holds open.
            "wait": lambda *a, **kw: FakeProc(delay=release.wait, exit_code=0),
            "show": lambda *a, **kw: FakeProc(exit_code=0, stdout=b"13\n"),
        })
        home = self.make_home()
        sup = self.make_supervisor(runner=runner, home=home, env={"PATH": "/usr/bin"})
        hub = self.make_hub(home=home, supervisor=sup)
        try:
            report = await hub.on_load()
            self.assertEqual(report.action.value, "adopted")
            state = hub.get_state()
            self.assertEqual(state["load"]["action"], "adopted")
            self.assertEqual(state["load"]["detail"], report.detail)
            self.assertTrue(state["unit"]["adopted"])
            # state_changed fired for the on_load completion.
            self.assertGreater(self.recorder.count(EVENT_STATE_CHANGED), 0)
        finally:
            release.set()  # let the adopt watcher settle
            await hub.stop_tasks()

    async def test_adopted_abnormal_exit_waits_for_session_observation(self):
        class Probe:
            def __init__(self):
                self.session = GameModeSession(
                    known=True, active=True, ready=False, id="session-a"
                )

            async def probe(self):
                return self.session

        runner = DispatchRunner({
            "is-active": lambda *a, **kw: FakeProc(
                exit_code=0, stdout=b"active\n"
            ),
            # The adopted unit ends with an abnormal status immediately.
            "wait": lambda *a, **kw: FakeProc(exit_code=1),
            "show": lambda *a, **kw: FakeProc(exit_code=0, stdout=b"1\n"),
        })
        home = self.make_home()
        sup = self.make_supervisor(
            runner=runner, home=home, env={"PATH": "/usr/bin"}
        )
        probe = Probe()
        hub = self.make_hub(
            home=home,
            supervisor=sup,
            session_probe=probe,
            state_store=PluginStateStore(),
        )
        # Injected supervisors do not get the default supervisor's automatic
        # callback wiring; connect it explicitly for this notification test.
        sup._on_exit = hub.on_unit_exit
        try:
            await hub.on_load()
            await self.wait_until(
                lambda: sup.last_exit is not None,
                2,
                "adopted unit did not deliver its exit",
            )
            self.assertEqual(self.recorder.payloads(EVENT_NOTIFICATION), [])

            # The first ready observation makes the buffered exit attributable.
            probe.session = GameModeSession(
                known=True, active=True, ready=True, id="session-a", display=":0"
            )
            await hub._autostart.refresh()
            payloads = self.recorder.payloads(EVENT_NOTIFICATION)
            self.assertEqual(len(payloads), 1)
            self.assertEqual(payloads[0]["kind"], "unexpected_exit")

            # Duplicate exit delivery and another refresh remain deduplicated.
            hub.on_unit_exit(sup.last_exit)
            await hub._autostart.refresh()
            self.assertEqual(len(self.recorder.payloads(EVENT_NOTIFICATION)), 1)
        finally:
            await hub.stop_tasks()


# --------------------------------------------- poll outcome only on change ---


class PollOutcomeTests(StateHubTestBase):
    """state_changed fires for a poll-outcome TRANSITION (the first
    result counts as a change) but NOT again on every identical failing
    tick."""

    async def test_transition_fires_once_not_per_tick(self):
        proc, sock = await spawn_mock(self.root, "--fixture", "one_game")
        home = self.make_home()
        sup = self.make_supervisor(
            runner=DispatchRunner(), home=home, env={"PATH": "/usr/bin"}
        )
        hub = self.make_hub(home=home, supervisor=sup, sock_path=sock)
        try:
            await hub.start_tasks()
            # First tick: the outcome None -> ok IS a change (fires).
            await self.wait_until(
                lambda: hub.get_state()["poll"]["outcome"] == "ok",
                10,
                f"events: {self.recorder.names()}",
            )
            count_at_ok = self.recorder.count(EVENT_STATE_CHANGED)
            self.assertGreaterEqual(count_at_ok, 1)

            # Kill the mock: OK -> CONNECT_ERROR-family. (The kill may
            # land mid-exchange first — a NO_ANSWER tick — so the shift
            # may cross two outcomes before settling.)
            proc.kill()
            await proc.wait()

            await self.wait_until(
                lambda: hub.get_state()["poll"]["outcome"] == "connect_error"
                and hub.get_state()["poll"]["consecutive_failures"] >= 2,
                10,
                f"events: {self.recorder.names()}",
            )
            count_at_transition = self.recorder.count(EVENT_STATE_CHANGED)
            # The transition fired (the outcome moved off ok).
            self.assertGreater(count_at_transition, count_at_ok)
            transition_payloads = [
                p
                for p in self.recorder.payloads(EVENT_STATE_CHANGED)
                if p["poll"]["outcome"] == "connect_error"
            ]
            self.assertTrue(transition_payloads)

            # >=2 more identical failing ticks pass: NOT one more event.
            await self.wait_until(
                lambda: hub.get_state()["poll"]["consecutive_failures"] >= 4,
                10,
                f"events: {self.recorder.names()}",
            )
            await asyncio.sleep(0.2)
            self.assertEqual(
                self.recorder.count(EVENT_STATE_CHANGED), count_at_transition
            )
        finally:
            await hub.stop_tasks()
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


# ------------------------------------------------- callables never raise ---


class NeverRaiseTests(StateHubTestBase):
    """The three callables NEVER raise out of the RPC: a crash returns
    the internal_error dict (or a minimal snapshot with the error
    detail)."""

    class ExplodingSupervisor:
        """A supervisor whose start()/stop() raise mid-await; the unit-
        state attributes read normally until ``explode`` is set (then
        even the snapshot read fails)."""

        def __init__(self):
            self.explode = False
            self.adopted = False
            self.last_exit = None

        @property
        def running(self):
            if self.explode:
                raise RuntimeError("boom mid-read")
            return False

        async def start(self):
            raise RuntimeError("boom mid-await")

        async def stop(self):
            raise RuntimeError("boom mid-await")

    async def test_call_start_never_raises(self):
        sup = self.ExplodingSupervisor()
        hub = self.make_hub(home=self.make_home(), supervisor=sup)
        result = await hub.call_start()  # must NOT raise
        self.assertIsInstance(result, dict)
        self.assertEqual(result["outcome"], "internal_error")
        self.assertIsNone(result["exit_code"])
        self.assertTrue(result["detail"])

    async def test_call_stop_never_raises(self):
        sup = self.ExplodingSupervisor()
        hub = self.make_hub(home=self.make_home(), supervisor=sup)
        result = await hub.call_stop()  # must NOT raise
        self.assertIsInstance(result, dict)
        self.assertEqual(result["outcome"], "internal_error")
        self.assertIsNone(result["exit_code"])
        self.assertTrue(result["detail"])

    async def test_call_get_state_never_raises(self):
        sup = self.ExplodingSupervisor()
        hub = self.make_hub(home=self.make_home(), supervisor=sup)
        sup.explode = True  # even the snapshot read fails now
        result = await hub.call_get_state()  # must NOT raise
        self.assertIsInstance(result, dict)
        self.assertIn("detail", result)
        self.assertIn("internal_error", result["detail"])

    async def test_spawn_failure_rides_as_start_error(self):
        # The REAL supervisor maps a raising runner into START_ERROR:
        # the hub returns that as a plain dict — still no exception.
        home, appimage, env = self.all_pass_env()

        def boom(*args, **kwargs):
            raise OSError(2, "No such file or directory: 'systemd-run'")

        runner = DispatchRunner({"run": boom})
        sup = self.make_supervisor(runner=runner, home=home, env=env)
        hub = self.make_hub(home=home, supervisor=sup)
        try:
            result = await hub.call_start()  # must NOT raise
            self.assertEqual(result["outcome"], "start_error")
            self.assertIsNone(result["exit_code"])
        finally:
            await hub.stop_tasks()


# ------------------------------------------- default supervisor wiring ---


class DefaultSupervisorWiringTests(StateHubTestBase):
    """The hub's DEFAULT supervisor is built with the exit callback wired
    (the supervisor's docstring names Piece 8 as its consumer): an exit
    delivery fires state_changed immediately, not only via the per-tick
    safety net. The default supervisor's REAL runner is never called
    here (no start/stop/on_load runs), so no real systemd is touched."""

    async def test_default_supervisor_exit_is_wired(self):
        hub = StateHub(home=self.make_home(), uid=UID, emit=self.recorder)
        wired = getattr(hub._supervisor, "_on_exit", None)
        # Bound methods are fresh objects per attribute access: compare
        # the instance + the function, not the bound-method identity.
        self.assertIsNotNone(wired)
        self.assertIs(wired.__self__, hub)
        self.assertIs(wired.__func__, StateHub.on_unit_exit)
        before = self.recorder.count(EVENT_STATE_CHANGED)
        # The delivery itself is the supervisor's job (_record_exit);
        # the hub's side must emit exactly one state_changed.
        hub.on_unit_exit(
            SupervisorResult(outcome=StartOutcome.ENDED_OK, exit_code=0, detail="x")
        )
        self.assertEqual(self.recorder.count(EVENT_STATE_CHANGED), before + 1)


# ------------------------------------------------------------ import ---


class SurfaceNameTests(unittest.TestCase):
    """The five surface names, spelled out independently of state_hub:
    namespaced vaultime_* (other plugins share the loader's global
    namespace — NEVER a bare global name)."""

    def test_surface_names_are_namespaced(self):
        self.assertEqual(EVENT_STATUS_CHANGED, "vaultime_status_changed")
        self.assertEqual(EVENT_STATE_CHANGED, "vaultime_state_changed")
        self.assertEqual(EVENT_NOTIFICATION, "vaultime_notification")
        self.assertEqual(CALLABLE_GET_STATE, "vaultime_get_state")
        self.assertEqual(CALLABLE_START, "vaultime_start")
        self.assertEqual(CALLABLE_STOP, "vaultime_stop")
        self.assertEqual(CALLABLE_SET_AUTOSTART, "vaultime_set_autostart")
        self.assertEqual(
            CALLABLE_GET_NOTIFICATIONS, "vaultime_get_notifications"
        )
        self.assertEqual(
            CALLABLE_ACK_NOTIFICATION, "vaultime_ack_notification"
        )

    def test_plugin_callables_are_public_methods_with_pinned_names(self):
        # LIVE-VERIFIED Decky surface (Decky Loader 3.3.1, Deck,
        # 2026-12-17): the loader exposes the Plugin class's PUBLIC
        # METHODS as the frontend routes (method name == route name; no
        # imperative registration API exists). The three public method
        # names must equal the wire-contract constants byte for byte
        # (main.py pins them too, at import time).
        import main

        self.assertEqual(
            main.Plugin.vaultime_get_state.__name__, CALLABLE_GET_STATE
        )
        self.assertEqual(main.Plugin.vaultime_start.__name__, CALLABLE_START)
        self.assertEqual(main.Plugin.vaultime_stop.__name__, CALLABLE_STOP)
        self.assertEqual(
            main.Plugin.vaultime_set_autostart.__name__, CALLABLE_SET_AUTOSTART
        )
        self.assertEqual(
            main.Plugin.vaultime_get_notifications.__name__,
            CALLABLE_GET_NOTIFICATIONS,
        )
        self.assertEqual(
            main.Plugin.vaultime_ack_notification.__name__,
            CALLABLE_ACK_NOTIFICATION,
        )


# ---------------------------------- main.py glue: callables + coroutine emit ---


class CallableDelegationTests(unittest.IsolatedAsyncioTestCase):
    """The three Plugin callables ARE the Decky-exposed routes (live-
    verified Decky 3.3.1): they delegate to the hub when it is built,
    return the not-initialised fallback dicts otherwise, and NEVER
    raise."""

    class FakeHub:
        """Duck-typed hub: the three call_* coroutines answer with
        canned dicts (the shapes state_hub's own callables return)."""

        def __init__(self):
            self.state = {"detail": "fake snapshot"}
            self.started = {
                "outcome": "started",
                "exit_code": None,
                "detail": "",
                "blocked_by": [],
            }
            self.stopped = {
                "outcome": "stopped",
                "exit_code": None,
                "detail": "",
                "blocked_by": [],
            }

        async def call_get_state(self):
            return self.state

        async def call_start(self):
            return self.started

        async def call_stop(self):
            return self.stopped

        async def call_set_autostart(self, enabled):
            return {"ok": True, "autostart": enabled}

        async def call_get_notifications(self):
            return []

        async def call_ack_notification(self, notification_id):
            return {"ok": bool(notification_id)}

    async def test_delegates_to_the_hub(self):
        import main

        plugin = main.Plugin()
        hub = self.FakeHub()
        plugin._hub = hub
        self.assertEqual(await plugin.vaultime_get_state(), hub.state)
        self.assertEqual(await plugin.vaultime_start(), hub.started)
        self.assertEqual(await plugin.vaultime_stop(), hub.stopped)
        self.assertEqual(
            await plugin.vaultime_set_autostart(True),
            {"ok": True, "autostart": True},
        )
        self.assertEqual(await plugin.vaultime_get_notifications(), [])
        self.assertEqual(
            await plugin.vaultime_ack_notification("notification-id"),
            {"ok": True},
        )

    async def test_uninitialised_fallbacks_never_raise(self):
        import main

        plugin = main.Plugin()  # _hub is the class-attribute None
        state = await plugin.vaultime_get_state()  # must NOT raise
        self.assertEqual(state, {"detail": "backend not initialised"})
        start = await plugin.vaultime_start()  # must NOT raise
        self.assertEqual(start["outcome"], "internal_error")
        self.assertIsNone(start["exit_code"])
        self.assertEqual(start["detail"], "backend not initialised")
        self.assertEqual(start["blocked_by"], [])
        stop = await plugin.vaultime_stop()  # must NOT raise
        self.assertEqual(stop["outcome"], "internal_error")
        self.assertIsNone(stop["exit_code"])
        self.assertEqual(stop["detail"], "backend not initialised")
        self.assertEqual(stop["blocked_by"], [])
        autostart = await plugin.vaultime_set_autostart(True)
        self.assertFalse(autostart["ok"])
        self.assertEqual(await plugin.vaultime_get_notifications(), [])
        acknowledgement = await plugin.vaultime_ack_notification("id")
        self.assertFalse(acknowledgement["ok"])


class HubEmitCoroutineTests(unittest.TestCase):
    """_hub_emit vs the LIVE-VERIFIED emitter (Decky 3.3.1: `decky.emit`
    is an ASYNC function): a coroutine-returning emitter's coroutine is
    scheduled on the running loop and awaited; a sync emitter still
    works; a missing emitter / no running loop drops without raising."""

    class FakeDecky:
        """A bare object: only the attributes a test sets exist, so the
        _EMIT_CANDIDATES probe sees exactly those (a MagicMock would
        auto-create emit_event/send_event and win the probe first).
        The logger: main._log goes through decky.logger when decky is
        not None, so the drop paths need a real one."""

        logger = logging.getLogger("decky-vaultime-test")

    def test_coroutine_emitter_is_scheduled_and_awaited(self):
        import main

        ran = {"flag": False}

        async def fake_emit(event_name, payload):
            ran["flag"] = True

        fake_decky = self.FakeDecky()
        fake_decky.emit = fake_emit

        async def drive():
            # _hub_emit runs INSIDE a running loop (the loader's asyncio
            # loop is where the hub callbacks live), then the loop gets
            # iterations to run the scheduled task.
            main._hub_emit("vaultime_state_changed", {"x": 1})
            await asyncio.sleep(0.05)

        with unittest_mock.patch.object(main, "decky", fake_decky):
            asyncio.run(drive())
        self.assertTrue(
            ran["flag"],
            "the emit coroutine was never awaited (not scheduled?)",
        )

    def test_sync_emitter_still_works(self):
        import main

        seen = []

        def fake_emit(event_name, payload):
            seen.append((event_name, payload))

        fake_decky = self.FakeDecky()
        fake_decky.emit = fake_emit
        with unittest_mock.patch.object(main, "decky", fake_decky):
            main._hub_emit("vaultime_status_changed", {"status": 1})
        self.assertEqual(seen, [("vaultime_status_changed", {"status": 1})])

    def test_no_emitter_drops_without_raising(self):
        import main

        # A FakeDecky with NO emit attribute: the probe finds nothing,
        # _hub_emit logs one debug line and returns.
        with unittest_mock.patch.object(main, "decky", self.FakeDecky()):
            main._hub_emit("vaultime_state_changed", {"x": 1})  # must NOT raise

    def test_no_running_loop_drops_without_raising(self):
        import main

        async def fake_emit(event_name, payload):
            raise AssertionError("must never run: no loop to run it on")

        fake_decky = self.FakeDecky()
        fake_decky.emit = fake_emit
        with unittest_mock.patch.object(main, "decky", fake_decky):
            # Sync context: get_running_loop() raises -> ONE log line,
            # drop (the coroutine is closed, never awaited).
            main._hub_emit("vaultime_state_changed", {"x": 1})


class ImportSafetyTests(unittest.TestCase):
    """main.py stays import-safe with decky absent (the glue's decky
    import is guarded; registration only runs inside init())."""

    def test_import_main_without_decky(self):
        # The premise: this dev machine has no decky module (it only
        # exists inside PluginLoader).
        self.assertNotIn("decky", sys.modules)
        import main  # noqa: F401 — must not raise

        self.assertTrue(hasattr(main, "Plugin"))
        for hook in ("init", "deinit", "_main", "_unload"):
            self.assertTrue(hasattr(main.Plugin, hook), hook)

    def test_loader_exec_module_without_plugin_dir_on_sys_path(self):
        # LIVE DECK FINDING (Decky Loader 3.3.1, Deck, 2026-12-17): the
        # frozen loader (decky_loader/plugin/sandboxed_plugin.py) execs
        # main.py via importlib with the plugin dir NOT on sys.path, so a
        # bare `from state_hub import ...` crashed with ModuleNotFoundError.
        # main.py now inserts its own dir first; replay the loader's exec.
        main_py = os.path.join(ROOT, "main.py")
        # Unique module name: never shadow the plain `main` the sibling
        # test above imports.
        probe_name = "_decky_vaultime_main_exec_probe"

        # The loader's view: no plugin dir on sys.path AND no plugin-local
        # module cached in sys.modules (a fresh interpreter — with the
        # cache, `import state_hub` would succeed without the path fix
        # and this test would prove nothing).
        saved_path = list(sys.path)
        saved_local = {
            name: mod
            for name, mod in sys.modules.items()
            if name != __name__
            and getattr(mod, "__file__", None)
            and os.path.abspath(mod.__file__).startswith(ROOT + os.sep)
        }
        try:
            for name in saved_local:
                del sys.modules[name]
            sys.path[:] = [p for p in saved_path if p not in (HERE, ROOT)]
            self.assertNotIn(ROOT, sys.path)

            # The loader's exact mechanism: spec_from_file_location +
            # module_from_spec + exec_module. Without main.py's sys.path
            # fix this raises ModuleNotFoundError: No module named
            # 'state_hub'.
            spec = importlib.util.spec_from_file_location(probe_name, main_py)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

            # It executes import-safe: Plugin present, the guarded decky
            # import stayed safe (decky is absent on this dev machine),
            # and main.py put the plugin dir back on sys.path itself.
            self.assertTrue(hasattr(module, "Plugin"))
            self.assertIsNone(module.decky)
            self.assertIn(ROOT, sys.path)
        finally:
            # Leave no trace: the probe module (should nothing have
            # registered it), sys.path, every purged plugin-local entry.
            sys.modules.pop(probe_name, None)
            sys.path[:] = saved_path
            sys.modules.update(saved_local)


if __name__ == "__main__":
    unittest.main(verbosity=2)