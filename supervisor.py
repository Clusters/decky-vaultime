#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Clusters
#
# SHIPS WITH THE PLUGIN — backend supervisor for Vaultime's Game Mode
# tracker as a transient systemd-user unit (Piece 6 / Milestone B).
# Python 3.12, stdlib only; deliberately NO 'import decky' (that name
# only exists inside PluginLoader) — an optional logging.Logger is
# injected by the caller.

"""Launcher + stopper for Vaultime's Game Mode tracker.

Vaultime 0.9's Game Mode support ships as a headless tracker that the
plugin runs as a TRANSIENT SYSTEMD-USER UNIT. The whole contract lives
on the plugin-author docs page — https://vaultime.org/docs/game-mode-plugins/
— and is settled; this module is its mechanical implementation.

Start command, EXACTLY (list argv, NEVER a shell):

    systemd-run --user --unit=vaultime-game-mode --collect --wait \
        -p PartOf=graphical-session.target -p KillMode=mixed \
        --setenv=DISPLAY=<gamescope first Xwayland> -- <path> --game-mode

- ``<path>`` is ONLY what ``launch.json`` names (re-read IMMEDIATELY
  before every start — see the hard rules below).
- ``--setenv=DISPLAY=...`` carries the DISPLAY value preflight surfaced
  from ``$XDG_RUNTIME_DIR/gamescope-environment``.
- ``PartOf=graphical-session.target`` ends Vaultime when Game Mode ends
  (Desktop switch); ``KillMode=mixed`` keeps the AppImage mount alive
  while Vaultime quits. Neither property is added to nor dropped from
  the command — the contract spells them out.
- ``--wait`` makes systemd-run return once Vaultime ended, WITH
  Vaultime's exit code — so the invocation runs as a task of its own,
  awaited by the supervisor, never blocking other work.
- The Decky backend gets NO XDG_RUNTIME_DIR and NO
  DBUS_SESSION_BUS_ADDRESS; ``make_systemd_env`` sets BOTH for the
  systemd-run child (else ``systemd-run --user`` cannot reach the user
  manager) and defensively STRIPS ``APPIMAGE_EXTRACT_AND_RUN`` so it can
  never leak into the unit. The ``systemctl`` invocations get the same
  env.

Stop command, EXACTLY:

    systemctl --user stop vaultime-game-mode

The first SIGTERM is tray-Quit semantics: Vaultime closes sessions,
backs up, takes seconds; a second stop is immediate. Stopping an
INACTIVE transient unit is NOT an error for us: systemctl either succeeds
or reports the normal "not loaded" case, which maps to ``NOT_RUNNING``.
Other nonzero exits and spawn failures map to ``STOP_ERROR`` with the
systemctl error in the detail, never a crash.

Vaultime exit codes (via ``--wait``) -> ``StartOutcome`` (Vaultime 0.9.1
contract; anything outside the table is ``UNKNOWN_EXIT``, carrying the
number):

    0   ENDED_OK                  ended as asked, by a signal or with gamescope
    1   FAILED                    generic failure — the reason is in its log
    10  REFUSED_NO_DATA_FOLDER    never ran in Desktop Mode (no data folder)
    11  REFUSED_DB_RESTORE        database won't open — needs Desktop Mode
    12  REFUSED_NO_SESSION_BUS    no session bus
    13  ALREADY_COUNTING          another Vaultime runs — explicitly NOT an
                                  error: the running one tracks play
    14  REFUSED_WRONG_DISPLAY     DISPLAY is not gamescope's first Xwayland
    15  RETRY_SOON                another still quitting (waited 120 s) —
                                  start again in a moment
    *   UNKNOWN_EXIT              carry the number

Every exit outcome carries a short human detail plus the journal hint
``journalctl --user -u vaultime-game-mode`` (``JOURNAL_HINT``).

When systemd-run itself fails BEFORE the service exists — unit
collision, bus unreachable — that is reported as ``START_ERROR``
distinctly, never as an invented Vaultime exit code. The runner raising
at spawn time (e.g. the binary is missing) is one signal. The other is a
nonzero systemd-run exit whose stderr does not contain the normal
``--wait`` final-status summary for that same exit code. Vaultime's
stdio goes to the unit's journal, never to systemd-run's stderr, but
systemd-run itself prints its informational runtime/exit summary to
stderr even after a normal Vaultime exit. Therefore stderr PRESENCE is
not a failure signal: a nonempty stderr is accepted as Vaultime's exit
only when its ``Main processes terminated with: ... status=N`` summary
matches the process return code. Systemd's reserved 200–254 setup
statuses remain START_ERROR even when propagated; signal status 255 is
a real unit result and follows the unknown-exit mapping. Empty stderr
retains the legacy mapping to the exit table.

How this module consumes the earlier pieces (hard rules):

- ``launchjson.read_launch_json`` is re-read IMMEDIATELY before every
  start and a stale ``LaunchInfo`` is never trusted (TOCTOU): a state
  that is not OK ends the start as ``LAUNCH_JSON_NOT_OK``.
- ``preflight.run_preflight`` gates the start: ``Preflight.ok`` False ->
  do NOT touch systemd-run — the start ends as ``PREFLIGHT_BLOCKED``
  carrying the FAILed check names (``blocked_by``) and the whole
  ``Preflight`` for the panel. WARN never blocks.
- ``subprocess_runner`` is injectable: EVERY systemd/systemctl
  invocation goes through it (default ``default_subprocess_runner`` ->
  real ``asyncio.create_subprocess_exec``), which is what makes this
  module testable without a real systemd.

Hard rules this module lives by:

- It NEVER runs as root: plugin.json must NOT carry the root flag —
  Vaultime runs as the player (deck) account, and a root backend would
  start whatever ``launch.json`` names as root.
- It starts ONLY what ``launch.json`` names — never bundles, downloads
  or updates Vaultime, and never does its own game detection (Vaultime's
  process-based detection is the single source of truth).
- It re-validates before EVERY start (fresh ``read_launch_json`` +
  fresh ``run_preflight``); nothing cached from an earlier start is
  trusted.
- ``start()``/``stop()``/``unit_active()`` never raise for
  contract-level outcomes — they always return a structured result (or
  a bool).

Orphan handling on load (Piece 7):

The Decky backend can be SIGKILLed on plugin stop (Decky Loader bugs
#975/#983): its children die with it — but the transient unit and the
Vaultime inside it are children of the systemd USER MANAGER, not of the
backend, so they OUTLIVE the killed backend. After a Decky restart a
HEALTHY tracker can be counting play with no backend owning it: the
fresh backend must ADOPT it (recognize it via ``is-active``, then watch
its end via ``systemctl --user wait`` + ``ExecMainStatus``, mapped
through the exit table above) — never start a second one (Vaultime
refuses a second instance with exit 13 anyway). A unit can also linger
INACTIVE (rare: ``--collect`` removes units on exit, but a
failed/error state survives until reset) — that residue is REAPED
(best-effort ``stop`` + ``reset-failed``). On the exit side, 13 is a
HEALTHY state (the running one tracks play) and 15 a wait-a-moment
state (start again in ~10 s — ``RETRY_SOON_DELAY_S``); ``retry_advice``
is the testable seed Piece 8 shows in the QAM.
"""

import asyncio
import collections.abc
import dataclasses
import enum
import logging
import os
import re

from launchjson import read_launch_json
from preflight import CheckState, Preflight, run_preflight

__all__ = [
    "UNIT_NAME",
    "JOURNAL_HINT",
    "RETRY_SOON_DELAY_S",
    "StartOutcome",
    "SupervisorResult",
    "LoadAction",
    "LoadReport",
    "retry_advice",
    "make_systemd_env",
    "default_subprocess_runner",
    "GameModeSupervisor",
]

# The one transient unit name the contract spells out.
UNIT_NAME = "vaultime-game-mode"

# The journal hint every exit-code outcome carries: Vaultime's own log
# lives in the user journal of this unit.
JOURNAL_HINT = f"journalctl --user -u {UNIT_NAME}"

# Defensive strip: this variable must NEVER leak into the unit.
_APPIMAGE_EXTRACT_AND_RUN = "APPIMAGE_EXTRACT_AND_RUN"

# How much of a raw stderr blob goes into a detail (diagnosis only).
_DETAIL_PREVIEW_LIMIT = 120

# Task name for the awaited systemd-run child.
_UNIT_TASK_NAME = "vaultime-game-mode-unit"

# Task name for the adopt watcher (Piece 7): an adopted orphaned unit
# ends via `systemctl --user wait`, never via a systemd-run child of our
# own — same unit-task slot, different watcher.
_ADOPT_TASK_NAME = "vaultime-game-mode-adopt"

# The retry delay the QAM advice quotes for RETRY_SOON: Vaultime waited
# 120 s for the other tracker to quit and gave up (exit 15) — start
# again in a moment. Piece 8 shows `retry_advice` in the QAM; the
# supervisor itself runs NO retry timers.
RETRY_SOON_DELAY_S = 10.0


class StartOutcome(enum.Enum):
    """How one start (or stop) ended.

    The exit-code outcomes (ENDED_OK .. RETRY_SOON, UNKNOWN_EXIT) come
    from Vaultime itself via ``systemd-run --wait``; the gate outcomes
    (PREFLIGHT_BLOCKED, LAUNCH_JSON_NOT_OK, ALREADY_RUNNING, START_ERROR)
    happen before — or instead of — a unit being spawned. ``STOPPED``,
    ``NOT_RUNNING`` and ``STOP_ERROR`` are the ``stop()`` outcomes; they
    share this enum because ``SupervisorResult`` is the one result type.
    """

    # -- gates: no unit was spawned ---------------------------------------
    PREFLIGHT_BLOCKED = "preflight_blocked"
    LAUNCH_JSON_NOT_OK = "launch_json_not_ok"
    ALREADY_RUNNING = "already_running"

    # -- start ------------------------------------------------------------
    STARTED = "started"
    # The binary named by launch.json changed since it was pinned
    # (e.g. a Vaultime update): refuse until the user confirms in the QAM.
    PIN_CHANGED = "pin_changed"

    # -- Vaultime exit codes (via systemd-run --wait) ----------------------
    ENDED_OK = "ended_ok"
    FAILED = "failed"
    REFUSED_NO_DATA_FOLDER = "refused_no_data_folder"
    REFUSED_DB_RESTORE = "refused_db_restore"
    REFUSED_NO_SESSION_BUS = "refused_no_session_bus"
    ALREADY_COUNTING = "already_counting"
    REFUSED_WRONG_DISPLAY = "refused_wrong_display"
    RETRY_SOON = "retry_soon"
    UNKNOWN_EXIT = "unknown_exit"

    # -- systemd-run failed before the service existed ---------------------
    START_ERROR = "start_error"

    # -- stop() -------------------------------------------------------------
    STOPPED = "stopped"
    NOT_RUNNING = "not_running"
    STOP_ERROR = "stop_error"


@dataclasses.dataclass(frozen=True)
class SupervisorResult:
    """One start/stop's classification.

    - ``outcome`` — the ``StartOutcome`` above.
    - ``exit_code`` — Vaultime's exit code when one is known (exit-code
      outcomes, and the raw systemd-run code behind a START_ERROR); None
      otherwise (gates, STOPPED, NOT_RUNNING and STOP_ERROR).
    - ``detail`` — short human reason; every exit-code outcome carries
      ``JOURNAL_HINT``.
    - ``preflight`` — the whole ``Preflight`` when one ran (the STARTED
      result and PREFLIGHT_BLOCKED carry it; the panel renders the
      per-check results from it).
    - ``blocked_by`` — names of the FAILed preflight checks (only for
      PREFLIGHT_BLOCKED; empty otherwise).
    """

    outcome: StartOutcome
    exit_code: int | None = None
    detail: str = ""
    preflight: Preflight | None = None
    blocked_by: list[str] = dataclasses.field(default_factory=list)


class LoadAction(enum.Enum):
    """What ``on_load`` did with the unit state it found at plugin load
    (Piece 7 orphan handling)."""

    # An orphaned unit was healthy and counting: adopted + watched.
    ADOPTED = "adopted"
    # Nothing loaded (LoadState not-found): nothing to do.
    CLEAN = "clean"
    # Lingering inactive residue: best-effort stop + reset-failed.
    REAPED = "reaped"
    # The systemctl probes themselves failed: cannot confirm the unit
    # state — report, never crash (a later start() may run fresh).
    UNKNOWN = "unknown"


@dataclasses.dataclass(frozen=True)
class LoadReport:
    """``on_load``'s verdict: what happened to the unit state found at
    plugin load, plus a short human detail (the QAM / the log show it)."""

    action: LoadAction
    detail: str = ""


def make_systemd_env(uid: int, base_env: collections.abc.Mapping[str, str]) -> dict[str, str]:
    """Pure env builder for the systemd-run/systemctl children.

    Decky hands the backend NO ``XDG_RUNTIME_DIR`` and NO
    ``DBUS_SESSION_BUS_ADDRESS`` — without both, ``systemd-run --user``
    cannot reach the user manager. This OVERRIDES/INSERTS both derived
    from ``uid`` (``/run/user/<uid>`` and its ``bus`` socket) and
    defensively STRIPS ``APPIMAGE_EXTRACT_AND_RUN`` so it can never leak
    into the unit. Everything else in ``base_env`` is kept untouched;
    ``base_env`` itself is never mutated.
    """
    env = dict(base_env)
    runtime_dir = f"/run/user/{uid}"
    env["XDG_RUNTIME_DIR"] = runtime_dir
    env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime_dir}/bus"
    env.pop(_APPIMAGE_EXTRACT_AND_RUN, None)
    return env


def default_subprocess_runner(program, *args, **kwargs):
    """The default ``subprocess_runner``: ``asyncio.create_subprocess_exec``
    passed through — list argv only, NEVER a shell. Exported so tests can
    prove they never fall through to it (a real exec of a real
    systemd-run/systemctl would touch the real user systemd)."""
    return asyncio.create_subprocess_exec(program, *args, **kwargs)


# ------------------------------------------------------- exit-code table ---


# Vaultime 0.9.1 exit codes -> (outcome, short human detail). Anything
# outside this table is UNKNOWN_EXIT, carrying the number. The journal
# hint is appended by the caller so the table stays the pure mapping.
_EXIT_TABLE = {
    0: (
        StartOutcome.ENDED_OK,
        "ended as asked, by a signal or with gamescope",
    ),
    1: (
        StartOutcome.FAILED,
        "generic failure — the reason is in Vaultime's log",
    ),
    10: (
        StartOutcome.REFUSED_NO_DATA_FOLDER,
        "Vaultime never ran in Desktop Mode (no data folder)",
    ),
    11: (
        StartOutcome.REFUSED_DB_RESTORE,
        "the database does not open — it needs Desktop Mode to restore",
    ),
    12: (
        StartOutcome.REFUSED_NO_SESSION_BUS,
        "no session bus",
    ),
    13: (
        StartOutcome.ALREADY_COUNTING,
        "another Vaultime is already running — the running one tracks "
        "play; this is NOT an error",
    ),
    14: (
        StartOutcome.REFUSED_WRONG_DISPLAY,
        "DISPLAY is not gamescope's first Xwayland display",
    ),
    15: (
        StartOutcome.RETRY_SOON,
        "another Vaultime is still quitting (it waited 120 s) — start "
        "again in a moment",
    ),
}

# The outcomes that describe a Vaultime run that ended: their detail
# carries JOURNAL_HINT. START_ERROR from systemd-run itself has no
# Vaultime log behind it, so it is deliberately NOT in here.
_EXIT_OUTCOMES = frozenset(
    outcome for outcome, _ in _EXIT_TABLE.values()
) | {StartOutcome.UNKNOWN_EXIT}


def _map_exit_code(code: int) -> tuple[StartOutcome, str]:
    """One Vaultime exit code -> (outcome, human detail). Never raises;
    anything outside the contract table is UNKNOWN_EXIT."""
    entry = _EXIT_TABLE.get(code)
    if entry is None:
        return (
            StartOutcome.UNKNOWN_EXIT,
            f"exit code {code} (outside the Vaultime 0.9 exit table)",
        )
    return entry


def _stderr_preview(stderr: bytes) -> str:
    """At most ~120 characters of systemd-run's stderr, for diagnosis."""
    text = (stderr or b"").decode("utf-8", errors="replace").strip()
    if len(text) > _DETAIL_PREVIEW_LIMIT:
        text = text[:_DETAIL_PREVIEW_LIMIT] + "…"
    return text


_WAIT_TERMINATION_RE = re.compile(
    r"Main processes terminated with:[^\n]*"
    r"\bcode=(?P<kind>[a-z]+)[^\n]*\bstatus=(?P<status>[^\s/]+)",
    re.IGNORECASE,
)


def _wait_summary_matches_exit(stderr: bytes, code: int) -> bool:
    """Whether systemd-run's normal ``--wait`` summary proves that its
    return code came from the unit's main process.

    Without ``--quiet`` systemd-run writes this summary to stderr even
    for an ordinary nonzero Vaultime exit. Startup errors do not have a
    matching final-status line. For a normal exit, the numeric status
    must equal the process return code. Systemd's reserved 200–254 setup
    statuses are startup failures even when that number is propagated,
    since Vaultime never ran in those cases. For a signal, systemd-run
    uses its exception status (255) and prints the signal name instead;
    that is also a real unit result and must remain UNKNOWN_EXIT, not
    become a startup error. This keeps the cases distinct without
    changing the contract's exact argv or relying on stderr being empty.
    """
    text = (stderr or b"").decode("utf-8", errors="replace")
    match = _WAIT_TERMINATION_RE.search(text)
    if match is None:
        return False
    if match.group("kind").lower() == "killed":
        return code == 255
    status = match.group("status")
    if not status.isdigit():
        return False
    status_code = int(status)
    if 200 <= status_code <= 254:
        # systemd reserves these for failures while preparing ExecStart;
        # systemd-run propagates them even though Vaultime never ran.
        return False
    return status_code == code


def _stop_reports_not_loaded(code: int, stderr: bytes) -> bool:
    """Whether a failed ``systemctl stop`` is the benign not-loaded case.

    systemd commonly uses exit 5 for an unloaded unit, but the diagnostic
    is the portable signal across systemd versions. An empty stderr with
    exit 5 is accepted too (older/systemd-built fakes and some builds do
    not print the diagnostic). Any other stderr is a genuine failure,
    even when the numeric code happens to be 5.
    """
    raw = stderr or b""
    if code == 5 and not raw.strip():
        return True
    text = raw.decode("utf-8", errors="replace").lower()
    markers = (
        f"unit {UNIT_NAME}.service not loaded",
        f"unit {UNIT_NAME} not loaded",
        f"unit {UNIT_NAME}.service not found",
        f"unit {UNIT_NAME} not found",
        f"unit {UNIT_NAME}.service not-found",
        f"unit {UNIT_NAME} not-found",
        f"unit {UNIT_NAME}.service could not be found",
        f"unit {UNIT_NAME} could not be found",
        f"unit file {UNIT_NAME}.service does not exist",
        f"unit file {UNIT_NAME} does not exist",
    )
    return any(marker in text for marker in markers)


def _parse_exec_main_status(raw: str | None) -> int | None:
    """``systemctl --user show -p ExecMainStatus --value`` stdout -> the
    exit code as an int, or None when it is unparseable ("unknown",
    empty, garbage — the unit vanished before its status was readable).
    Never raises."""
    if raw is None:
        return None
    try:
        return int(raw.strip())
    except ValueError:
        return None


def _result(outcome: StartOutcome, detail: str, **fields) -> SupervisorResult:
    """Build a result, appending the journal hint for exit-code outcomes
    (gates/stop outcomes have no Vaultime log behind them)."""
    if outcome in _EXIT_OUTCOMES:
        detail = f"{detail} — {JOURNAL_HINT}"
    return SupervisorResult(outcome=outcome, detail=detail, **fields)


def retry_advice(result: SupervisorResult) -> str:
    """One line of QAM advice for an exit result (Piece 8 shows it), or
    "" for outcomes that need no advice. The testable seed of the
    RETRY_SOON / ALREADY_COUNTING semantics: 13 is a HEALTHY state (the
    running one tracks play — adopt or leave it, never start a second
    one), 15 a wait-a-moment state (start again in ~RETRY_SOON_DELAY_S
    seconds). The supervisor itself runs NO retry timers."""
    if result.outcome is StartOutcome.RETRY_SOON:
        return (
            f"start again in ~{RETRY_SOON_DELAY_S:.0f} s (another tracker is "
            "still quitting; it gave up after 120 s)"
        )
    if result.outcome is StartOutcome.ALREADY_COUNTING:
        return (
            "no action — the already-running Vaultime tracks play (adopt "
            "or leave it; never start a second one)"
        )
    return ""


# ------------------------------------------------------------- supervisor ---


class GameModeSupervisor:
    """Starts/stops Vaultime's Game Mode tracker as the transient unit
    ``vaultime-game-mode``.

    Construction (all keyword-only):

    - ``home`` — the player's home (deck on Deck): the preflight data
      folder is ``<home>/.local/share/com.vaultime.app``.
    - ``uid`` — the player's uid: derives ``/run/user/<uid>`` for the
      child env (and the preflight runtime dir when the base env carries
      no ``XDG_RUNTIME_DIR``).
    - ``launch_json_home`` — where ``launch.json`` is read from; None
      means ``home`` (the same player home).
    - ``env`` — the base environment for the children; None means
      ``os.environ`` (resolved live at call time). ``make_systemd_env``
      then overrides/inserts ``XDG_RUNTIME_DIR`` +
      ``DBUS_SESSION_BUS_ADDRESS`` from ``uid`` and strips
      ``APPIMAGE_EXTRACT_AND_RUN``. An ``XDG_RUNTIME_DIR`` /
      ``DBUS_SESSION_BUS_ADDRESS`` present in this base env is ALSO what
      preflight probes (the dev/test seam: on Deck the backend has
      neither, so preflight derives ``/run/user/<uid>`` exactly like the
      child env does).
    - ``subprocess_runner`` — async callable ``(program, *args, env=...)``
      returning a process object; None means ``default_subprocess_runner``
      (real ``asyncio.create_subprocess_exec``). Every systemd/systemctl
      invocation goes through it — that is what makes this testable
      without a real systemd.
    - ``logger`` — optional ``logging.Logger`` (injected, no decky
      import).
    - ``on_exit`` — optional callback ``on_exit(SupervisorResult)``:
      fires (synchronously, exception-guarded) when the awaited unit
      task ends, with the exit result (the same object ``last_exit``
      holds right after). Piece 8 wires it into a Decky event.

    Surface:

    - ``await start()`` — single-flight: a second start while a unit
      task is in flight (including the pre-spawn phase) is
      ``ALREADY_RUNNING`` — no second unit, ever. Flow: FRESH
      ``read_launch_json`` (not OK -> ``LAUNCH_JSON_NOT_OK``) -> FRESH
      ``run_preflight`` (not ok -> ``PREFLIGHT_BLOCKED`` carrying
      ``blocked_by``; WARN never blocks) -> spawn systemd-run with the
      exact contract argv and keep the awaited task. Returns
      ``STARTED`` once the process is spawned; the exit result arrives
      later via ``on_exit`` + ``last_exit``.
    - ``await stop()`` — ``systemctl --user stop vaultime-game-mode``:
      exit 0 -> ``STOPPED``; the normal inactive/not-loaded case ->
      ``NOT_RUNNING``; any other nonzero exit or spawn failure ->
      ``STOP_ERROR`` with a visible detail. Never raises.
    - ``await unit_active()`` — ``systemctl --user is-active``: stdout
      ``active`` -> True, anything else False; never raises. Piece 7's
      orphan adoption builds on this (a unit loaded while the backend
      was down is adopted, not second-started).
    - ``running`` (bool — the awaited unit task is alive), ``last_exit``
      (``SupervisorResult | None`` — the most recent unit exit result).
    - ``await on_load()`` — Piece 7 orphan handling, called RIGHT AFTER
      plugin load: adopt an orphaned unit (``ADOPTED``), reap lingering
      residue (``REAPED``), report clean (``CLEAN``), or report that the
      systemctl probes failed (``UNKNOWN``) — a ``LoadReport``, never a
      raise for runtime failures.
    - ``adopted`` (bool — True once ``on_load`` adopted an orphaned
      unit; the adopt watcher then occupies the unit-task slot, so
      ``start()`` is ``ALREADY_RUNNING`` until the adopted unit ends).

    Teardown note (Piece 8): the awaited task lives until Vaultime ends
    on its own — cancelling it does NOT stop the unit; only
    ``stop()`` (systemctl) does. On plugin unload, decide whether the
    tracker should keep counting (leave the unit alone) or be stopped.
    """

    def __init__(
        self,
        *,
        home,
        uid: int,
        launch_json_home=None,
        env=None,
        subprocess_runner=None,
        logger: logging.Logger | None = None,
        on_exit=None,
        launch_pin=None,
    ) -> None:
        self._home = str(home)
        self._launch_pin = launch_pin  # optional LaunchPin.PinStore
        self._uid = uid
        self._launch_json_home = (
            str(launch_json_home) if launch_json_home is not None else self._home
        )
        self._env = env  # None -> os.environ, resolved live at call time
        self._runner = (
            subprocess_runner if subprocess_runner is not None else default_subprocess_runner
        )
        self._logger = logger
        self._on_exit = on_exit
        self._task: asyncio.Task | None = None
        self._starting = False
        self._last_exit: SupervisorResult | None = None
        self._adopted = False  # Piece 7: on_load adopted an orphan

    # -- state ----------------------------------------------------------

    @property
    def home(self) -> str:
        return self._home

    @property
    def uid(self) -> int:
        return self._uid

    @property
    def running(self) -> bool:
        """True while the awaited unit task is alive (Vaultime runs, or
        its exit has not been processed yet)."""
        return self._task is not None and not self._task.done()

    @property
    def last_exit(self) -> SupervisorResult | None:
        """The most recent unit exit result, or None before the first
        unit ended / while a newly spawned run is superseding it."""
        return self._last_exit

    @property
    def adopted(self) -> bool:
        """True once ``on_load`` adopted an orphaned unit (Piece 7): the
        tracker was healthy while the backend was down. While the adopt
        watcher holds the unit-task slot, ``start()`` returns
        ``ALREADY_RUNNING`` — no second unit, ever."""
        return self._adopted

    # -- env -------------------------------------------------------------

    def _base_env(self):
        return self._env if self._env is not None else os.environ

    def _child_env(self) -> dict[str, str]:
        """The env for a systemd/systemctl child: contract overrides +
        defensive strip (see ``make_systemd_env``)."""
        return make_systemd_env(self._uid, self._base_env())

    # -- start ------------------------------------------------------------

    async def start(self) -> SupervisorResult:
        """Start the tracker as the transient unit. Single-flight: while
        a unit task is in flight (including the pre-spawn phase), a
        second start is ``ALREADY_RUNNING`` — no second unit, ever.

        Re-validates from scratch every time (hard rule): fresh
        ``read_launch_json``, fresh ``run_preflight``; a stale
        ``LaunchInfo`` is never trusted (TOCTOU). Returns ``STARTED``
        once systemd-run is spawned; the unit's exit result arrives via
        ``on_exit`` and ``last_exit``. Never raises for
        contract-level outcomes.
        """
        if self.running or self._starting:
            return _result(
                StartOutcome.ALREADY_RUNNING,
                f"the {UNIT_NAME} unit task is already in flight",
            )
        self._starting = True
        try:
            return await self._start_inner()
        finally:
            self._starting = False

    async def _start_inner(self) -> SupervisorResult:
        # -- 1. FRESH launch.json read: only what it names may be started --
        read = await asyncio.to_thread(read_launch_json, self._launch_json_home)
        if not read.good:
            return _result(
                StartOutcome.LAUNCH_JSON_NOT_OK,
                f"launch.json {read.state.value}: {read.detail}",
            )

        # -- 1b. Launch-binary pin: a changed binary must not start
        # silently (autostart included) until the user confirms it. ---
        if self._launch_pin is not None:
            state, _current = await asyncio.to_thread(
                self._launch_pin.check, read.info.path, read.info.version
            )
            if state == "unpinned":
                # First trust: pin and proceed.
                await asyncio.to_thread(
                    self._launch_pin.pin_now, read.info.path, read.info.version
                )
            elif state == "changed":
                return _result(
                    StartOutcome.PIN_CHANGED,
                    "the binary named by launch.json changed since it was "
                    "pinned — confirm the new Vaultime binary in the QAM "
                    "before starting",
                )

        # -- 2. FRESH preflight: the gate. WARN/UNKNOWN never block. ------
        base = self._base_env()
        pf = await asyncio.to_thread(
            run_preflight,
            home=self._home,
            xdg_runtime_dir=base.get("XDG_RUNTIME_DIR") or None,
            uid=self._uid,
            appimage_path=read.info.path,  # launch.json is OK here: pass it
            dbus_session_bus_address=base.get("DBUS_SESSION_BUS_ADDRESS") or None,
            logger=self._logger,
        )
        if not pf.ok:
            failed = [r for r in pf.results if r.state is CheckState.FAIL]
            return _result(
                StartOutcome.PREFLIGHT_BLOCKED,
                "; ".join(f"{r.name.value}: {r.detail}" for r in failed),
                preflight=pf,
                blocked_by=[r.name.value for r in failed],
            )

        # -- 3. Spawn: the EXACT contract argv, list form, never a shell --
        display = pf.display
        if display is None:
            # Assert-guard: GAMESCOPE_DISPLAY PASS always carries a
            # DISPLAY and a FAIL makes pf.ok False, so this is
            # unreachable by construction. Made production-safe: log
            # critical and report START_ERROR instead of raising (start()
            # never raises).
            if self._logger is not None:
                self._logger.critical(
                    "vaultime supervisor: preflight passed without a DISPLAY — contract broken"
                )
            return _result(
                StartOutcome.START_ERROR,
                "internal: preflight passed but carried no DISPLAY (contract broken)",
            )
        argv = [
            "systemd-run",
            "--user",
            f"--unit={UNIT_NAME}",
            "--collect",
            "--wait",
            "-p",
            "PartOf=graphical-session.target",
            "-p",
            "KillMode=mixed",
            f"--setenv=DISPLAY={display}",
            "--",
            read.info.path,
            "--game-mode",
        ]
        try:
            proc = await self._runner(
                *argv,
                env=self._child_env(),
                # Vaultime's own stdio goes to the unit's journal. Keep
                # systemd-run's stderr for its normal --wait summary and
                # for startup diagnostics (see module docstring); stderr
                # presence alone is NOT a failure signal.
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except Exception as exc:  # noqa: BLE001 — a spawn failure (e.g.
            # systemd-run missing) is a START_ERROR, never an exception
            # out of start(). KeyboardInterrupt/SystemExit (BaseException)
            # still propagate.
            if self._logger is not None:
                self._logger.warning("vaultime supervisor: systemd-run spawn failed: %s", exc)
            return _result(
                StartOutcome.START_ERROR, f"systemd-run could not be started: {exc}"
            )

        # -- 4. Keep the awaited task; --wait returns Vaultime's exit code.
        # A successfully spawned run supersedes the previous run's exit.
        # Clear stale RETRY_SOON/FAILED guidance before the new task can
        # record its own result; failed gate/spawn attempts leave it intact.
        # A fresh spawn is by definition not an adopted orphan.
        self._adopted = False
        self._last_exit = None
        self._task = asyncio.create_task(self._await_unit(proc), name=_UNIT_TASK_NAME)
        result = _result(
            StartOutcome.STARTED,
            f"{UNIT_NAME} started (unit {UNIT_NAME})",
            preflight=pf,
        )
        self._log(result)
        return result

    async def _await_unit(self, proc) -> None:
        """Await one systemd-run --wait child: Vaultime ended -> map its
        exit code to an outcome, or report a systemd-run startup failure
        distinctly. Store the result as ``last_exit`` and fire ``on_exit``.
        Never raises for process-level outcomes."""
        try:
            _stdout, stderr = await proc.communicate()
        except asyncio.CancelledError:
            # Cancellation does NOT stop the unit (only systemctl stop
            # does); the exit result is simply not delivered this time.
            raise
        except Exception as exc:  # noqa: BLE001 — a broken pipe/etc. must
            # not vanish: report START_ERROR, carry the error.
            # KeyboardInterrupt/SystemExit (BaseException) still
            # propagate.
            if self._logger is not None:
                self._logger.warning(
                    "vaultime supervisor: awaiting the unit failed: %s", exc
                )
            self._record_exit(
                _result(StartOutcome.START_ERROR, f"awaiting systemd-run failed: {exc}")
            )
            return
        code = proc.returncode
        if code is None:
            # Should not happen after communicate(); treat as unknown,
            # never crash.
            code = -1
        if code != 0 and stderr and not _wait_summary_matches_exit(stderr, code):
            # systemd-run itself failed before Vaultime's exit could be
            # confirmed (unit collision, bus unreachable, ...). Its normal
            # --wait summary is also on stderr, so stderr presence alone is
            # not enough: only a matching final status proves that the raw
            # code is Vaultime's. Report START_ERROR distinctly; the raw
            # code is carried, never reinterpreted as a Vaultime exit code.
            self._record_exit(
                _result(
                    StartOutcome.START_ERROR,
                    "systemd-run failed before Vaultime's exit could be confirmed: "
                    f"{_stderr_preview(stderr)}",
                    exit_code=code,
                )
            )
            return
        outcome, detail = _map_exit_code(code)
        self._record_exit(_result(outcome, detail, exit_code=code))

    def _record_exit(self, result: SupervisorResult) -> None:
        """Store the exit result and fire ``on_exit`` (synchronous,
        exception-guarded — a misbehaving callback must not kill the
        task or the backend). Recording an exit ends any adoption: the
        adopted unit is gone, so ``adopted`` must not stay sticky — but
        only AFTER notifying: the hub reads ``adopted`` in ``on_exit``
        to recognise an adopted-unit exit and buffer it for session
        attribution."""
        self._last_exit = result
        self._log(result)
        self._notify(self._on_exit, result)
        self._adopted = False

    # -- stop --------------------------------------------------------------

    async def stop(self) -> SupervisorResult:
        """``systemctl --user stop vaultime-game-mode`` — the first
        SIGTERM is tray-Quit semantics (Vaultime closes sessions, backs
        up, takes seconds; a second stop is immediate). Stopping an
        INACTIVE transient unit is NOT an error for us: exit 0, or the
        normal not-loaded diagnostic, maps to ``NOT_RUNNING``. Other
        failures are visible as ``STOP_ERROR``. Never raises."""
        argv = ["systemctl", "--user", "stop", UNIT_NAME]
        try:
            proc = await self._runner(
                *argv,
                env=self._child_env(),
                # Keep stderr: a nonzero exit is benign only for the
                # normal not-loaded case, not for bus/permission failures.
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _stdout, stderr = await proc.communicate()
            code = proc.returncode
            if code is None:  # defensive: communicate() settled the process
                code = -1
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — systemctl missing or
            # broken: we cannot confirm anything about the unit; report a
            # visible STOP_ERROR (carrying the error) instead of raising.
            if self._logger is not None:
                self._logger.warning("vaultime supervisor: systemctl stop failed: %s", exc)
            return _result(StartOutcome.STOP_ERROR, f"systemctl stop failed: {exc}")
        if code == 0:
            result = _result(StartOutcome.STOPPED, f"{UNIT_NAME} stopped")
        elif _stop_reports_not_loaded(code, stderr):
            # "not loaded" for an inactive transient unit is the normal
            # case here — never an error, just NOT_RUNNING.
            result = _result(
                StartOutcome.NOT_RUNNING,
                f"{UNIT_NAME} is not running (systemctl stop exited {code})",
            )
        else:
            preview = _stderr_preview(stderr)
            detail = f"systemctl could not stop {UNIT_NAME} (exit {code})"
            if preview:
                detail = f"{detail}: {preview}"
            result = _result(StartOutcome.STOP_ERROR, detail)
        self._log(result)
        return result

    # -- unit_active --------------------------------------------------------

    async def unit_active(self) -> bool:
        """``systemctl --user is-active vaultime-game-mode``: stdout
        ``active`` -> True, anything else False. Never raises (a runner
        failure means the unit state cannot be confirmed: False). Piece
        7's orphan adoption builds on this."""
        argv = ["systemctl", "--user", "is-active", UNIT_NAME]
        try:
            proc = await self._runner(
                *argv,
                env=self._child_env(),
                # is-active ANSWERS on stdout ("active"/"inactive"/...):
                # it must be a PIPE, or communicate() sees nothing.
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _stderr = await proc.communicate()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — cannot confirm: False, never
            # an exception out (a missing/broken systemctl must not take
            # the backend down).
            return False
        return (stdout or b"").strip() == b"active"

    # -- orphan handling on load (Piece 7) ----------------------------------

    async def on_load(self) -> LoadReport:
        """Orphan handling, called RIGHT AFTER plugin load (Piece 8
        wires it into the backend's init): the transient unit outlives a
        SIGKILLed backend (the systemd user manager owns it), so the
        fresh backend must recognize and adopt it — or reap lingering
        residue. NEVER raises for runtime failures: a failing probe
        reports ``LoadAction.UNKNOWN`` and the supervisor stays usable
        (a later ``start()`` may run fresh).

        - active unit -> ADOPT: mark ``adopted`` and occupy the
          unit-task slot with the adopt watcher (``systemctl --user
          wait`` + ``ExecMainStatus``, mapped through the EXISTING exit
          table), so ``start()`` is ``ALREADY_RUNNING`` — no second
          unit, ever.
        - not active + LoadState ``not-found`` -> CLEAN: nothing to do.
        - not active + any other LoadState -> REAP: best-effort
          ``stop()`` + ``reset-failed``.
        - the systemctl probes themselves failed -> UNKNOWN.
        """
        try:
            return await self._on_load_inner()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — on_load NEVER raises for
            # runtime failures: every inner step is already guarded;
            # this top-level guard makes the promise structural.
            # KeyboardInterrupt/SystemExit (BaseException) still
            # propagate.
            if self._logger is not None:
                self._logger.warning("vaultime supervisor: on_load failed: %s", exc)
            return LoadReport(
                action=LoadAction.UNKNOWN,
                detail=f"cannot confirm {UNIT_NAME} state: on_load failed ({exc})",
            )

    async def _on_load_inner(self) -> LoadReport:
        active = await self.unit_active()
        if active:
            return self._adopt_orphan()
        # Not active: probe the residue. --collect normally removes the
        # transient unit when it exits, but a failed/error state can
        # linger until reset — and a lingering unit must be reaped.
        state = await self._systemctl_show_value("LoadState")
        if state is None:
            return LoadReport(
                action=LoadAction.UNKNOWN,
                detail=(
                    f"cannot confirm {UNIT_NAME} state: the systemctl probes "
                    "failed (show LoadState); the backend cannot start until "
                    "systemd answers"
                ),
            )
        if state == "not-found":
            return LoadReport(
                action=LoadAction.CLEAN,
                detail=f"nothing to do: {UNIT_NAME} is not loaded (LoadState not-found)",
            )
        return await self._reap_residue(state)

    def _adopt_orphan(self) -> LoadReport:
        """ADOPT: the tracker is healthy and counting. Mark ``adopted``
        and occupy the unit-task slot with the adopt watcher — the
        existing single-flight then answers ``ALREADY_RUNNING`` to any
        ``start()``, so a second unit can never be spawned (Vaultime
        would refuse it with exit 13 anyway)."""
        self._adopted = True
        self._task = asyncio.create_task(
            self._watch_adopted_unit(), name=_ADOPT_TASK_NAME
        )
        return LoadReport(
            action=LoadAction.ADOPTED,
            detail=(
                f"adopted orphaned {UNIT_NAME} (healthy, counting play) — "
                "watching its end; never start a second one"
            ),
        )

    async def _watch_adopted_unit(self) -> None:
        """The adopt watcher: ``systemctl --user wait <unit>`` blocks
        until the adopted unit ends; then read its exit status with
        ``systemctl --user show -p ExecMainStatus --value <unit>`` and
        map it through the EXISTING exit table — the same plumbing as
        ``_await_unit`` (``last_exit`` + ``on_exit``). A failing
        wait/show records ``UNKNOWN_EXIT`` and ends the task: the
        supervisor stays usable (a later ``start()`` may run fresh).
        Never raises for process-level outcomes."""
        try:
            proc = await self._runner(
                "systemctl", "--user", "wait", UNIT_NAME,
                env=self._child_env(),
                # Nothing is read back from wait: the exit status comes
                # from the show probe below. DEVNULL keeps systemctl
                # chatter out of the backend's streams.
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.wait()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — wait itself failed
            # (systemctl missing/broken): the unit's fate is unknown;
            # report, never crash.
            if self._logger is not None:
                self._logger.warning(
                    "vaultime supervisor: adopt watcher (systemctl wait) "
                    "failed: %s",
                    exc,
                )
            self._record_exit(
                _result(
                    StartOutcome.UNKNOWN_EXIT,
                    f"adopted unit's fate unknown: systemctl wait failed ({exc})",
                )
            )
            return
        raw = await self._systemctl_show_value("ExecMainStatus")
        code = _parse_exec_main_status(raw)
        if code is None:
            # Unparseable (or the probe failed): the unit vanished
            # before its status was readable — UNKNOWN_EXIT with a
            # clear detail, never a raise.
            if raw is None:
                detail = (
                    "adopted unit ended before status was readable "
                    "(the status probe failed)"
                )
            else:
                detail = (
                    "adopted unit ended before status was readable "
                    f"(ExecMainStatus was {raw!r})"
                )
            self._record_exit(_result(StartOutcome.UNKNOWN_EXIT, detail))
            return
        # Parseable: the EXISTING exit table maps it (13 = HEALTHY
        # already-counting, 15 = wait-a-moment, ...) — the same
        # mapping + recording plumbing as _await_unit.
        outcome, detail = _map_exit_code(code)
        self._record_exit(_result(outcome, detail, exit_code=code))

    async def _reap_residue(self, state: str) -> LoadReport:
        """REAP: the unit is not active but still loaded (LoadState
        ``state``) — lingering residue. Best-effort: run the EXISTING
        ``stop()`` (its NOT_RUNNING/STOP_ERROR detail is carried into the
        report) and try ``systemctl --user reset-failed`` (result ignored).
        Never raises."""
        stop_result = await self.stop()
        reset_detail = "reset-failed attempted"
        try:
            proc = await self._runner(
                "systemctl", "--user", "reset-failed", UNIT_NAME,
                env=self._child_env(),
                # Best-effort: nothing is read back, the result is
                # ignored. DEVNULL keeps chatter out of the backend's
                # streams.
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.wait()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — best-effort: ignore.
            reset_detail = f"reset-failed failed ({exc})"
        return LoadReport(
            action=LoadAction.REAPED,
            detail=(
                f"reaped lingering {UNIT_NAME} (LoadState {state}): "
                f"stop -> {stop_result.outcome.value}, {reset_detail}"
            ),
        )

    async def _systemctl_show_value(self, prop: str) -> str | None:
        """``systemctl --user show -p <prop> --value <unit>`` -> the
        stripped stdout value, or None when the probe itself failed (the
        runner raised, exited nonzero, or returned no required value —
        the same stance as ``unit_active``). Never raises for
        process-level outcomes."""
        argv = ["systemctl", "--user", "show", "-p", prop, "--value", UNIT_NAME]
        try:
            proc = await self._runner(
                *argv,
                env=self._child_env(),
                # show ANSWERS on stdout ("not-found", "loaded", an
                # integer, ...): it must be a PIPE, or communicate()
                # sees nothing.
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _stderr = await proc.communicate()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — cannot probe: None, never an
            # exception out.
            return None
        if proc.returncode != 0:
            # A failed probe can still leave stdout empty (or even partial
            # output); never interpret that as a real LoadState/value.
            return None
        value = (stdout or b"").decode("utf-8", errors="replace").strip()
        if not value:
            # Required properties (LoadState, ExecMainStatus) must have a
            # value. Empty output is a failed probe, not residue/"unknown".
            return None
        return value

    # -- logging ------------------------------------------------------------

    def _log(self, result: SupervisorResult) -> None:
        """One line per start/stop outcome: info for the benign ones
        (started, ended as asked, already counting — NOT an error — and
        stopped), debug for NOT_RUNNING (also not an error), warning
        for everything else."""
        if self._logger is None:
            return
        outcome = result.outcome
        if outcome in (
            StartOutcome.STARTED,
            StartOutcome.ENDED_OK,
            StartOutcome.ALREADY_COUNTING,
            StartOutcome.STOPPED,
        ):
            self._logger.info("vaultime supervisor %s: %s", outcome.value, result.detail)
        elif outcome is StartOutcome.NOT_RUNNING:
            self._logger.debug("vaultime supervisor %s: %s", outcome.value, result.detail)
        else:
            self._logger.warning("vaultime supervisor %s: %s", outcome.value, result.detail)

    def _notify(self, callback, arg) -> None:
        if callback is None:
            return
        try:
            callback(arg)
        except Exception:  # noqa: BLE001 — the exit must survive a
            # misbehaving callback: log and move on.
            if self._logger is not None:
                self._logger.exception(
                    "vaultime supervisor: callback %r raised", callback
                )