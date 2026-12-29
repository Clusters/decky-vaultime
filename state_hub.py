#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Clusters
#
# SHIPS WITH THE PLUGIN — backend state hub for the decky-vaultime Decky
# plugin (Piece 8 / Milestone C): wires the long-lived pieces into ONE
# serializable snapshot + change events. Python 3.12, stdlib only;
# deliberately NO 'import decky' (that name only exists inside
# PluginLoader) — the decky event emitter is INJECTED by the caller
# (main.py glue), and an optional logging.Logger is injected by the
# caller too.

"""Backend state hub: ONE snapshot + the change events for the QAM.

The long-lived pieces — ``status_client.StatusPoller``,
``launchjson.LaunchJsonWatcher``, ``supervisor.GameModeSupervisor`` — are wired
into ONE JSON-serializable snapshot and change events.  The optional autostart
coordinator adds Game Mode session handling, while the plugin-owned state
store persists its preference, Stop suppression, and notification outbox.  The
QAM panel renders backend facts; it does not detect games or invent playtime.

The surface (every name is namespaced ``vaultime_*`` — other plugins share
the loader's global namespace, so NEVER a bare global name):

Callables (the frontend calls them via RPC; the bodies are the hub's
``call_*`` methods, registered by main.py):

- ``vaultime_get_state`` -> ``call_get_state()``: the whole snapshot.
- ``vaultime_start``     -> ``call_start()``:    start the tracker unit manually.
- ``vaultime_stop``      -> ``call_stop()``:     stop it and suppress this session's autostart.
- ``vaultime_set_autostart`` -> ``call_set_autostart(enabled)``: persist the plugin preference.
- ``vaultime_get_notifications`` -> pending frontend notification payloads.
- ``vaultime_ack_notification`` -> acknowledge a displayed toast.

Events (backend -> frontend, payloads are plain dicts):

- ``vaultime_status_changed`` — ``{"status": <nested dict>}`` on every
  poller update (every OK tick of the status socket).
- ``vaultime_state_changed`` — the FULL ``get_state()`` snapshot, on ANY
  change: unit start/stop/exit results (the hub wraps the supervisor
  calls so start()/stop() results also refresh the snapshot), on_load
  completion, launch.json watcher change, and poll-outcome CHANGE (not
  every tick — only when the poll outcome differs from the last reported
  one; the first result counts as a change).
- ``vaultime_notification`` — one persisted actionable notification payload;
  the frontend displays it and acknowledges its ID.

Snapshot schema (``get_state()``; every value JSON-serializable — enums
-> their ``.value`` strings, dataclasses -> plain dicts; ms stay RAW ms):

    {"setup":      {"state", "version", "path"}             # launch.json
     "unit":       {"running", "adopted",
                    "last_exit": {"outcome","exit_code","detail"} | None}
     "status":     the last-good VaultimeStatus as the EXACT nested dict
                   Vaultime sent (hidden entries keep their null title)
                   — or None before the first good tick
     "poll":       {"outcome", "consecutive_failures"}
     "preflight":  last start()'s run — {"ok", "results": [{name, state,
                    predicted_exit, detail, display, free_hint}...]}
                   — or None when no start ran preflight yet
     "load":       {"action", "detail"} from on_load — or None before
                   it ran
     "settings":   {"autostart": bool, "state_read_only": bool,
                    "state_error": str | None} — plugin-owned, not Vaultime config
     "advice":     retry_advice(last_exit) — "" when no advice applies}

Unload decision (documented, deliberate): ``stop_tasks()`` stops the
poller + watcher + autostart probe but does NOT stop the systemd unit — the tracker keeps
counting through a Decky restart, and the fresh backend ADOPTS it via
``on_load()`` (exactly Piece 7's path). Stopping the unit on unload would
throw away a healthy counting session.

Hard rule: the hub does not detect games, write Vaultime settings, or invent
playtime.  The status socket, launch.json and unit remain the sources of truth
(ms stay raw ms); formatting happens in the QAM panel.  Autostart only invokes
the supervisor's normal fresh-launch.json + preflight start path.

Test seams: ``supervisor`` is injectable (tests pass one built with a
fake subprocess_runner); ``emit`` is an injected callable
``emit(event_name: str, payload: dict)`` (main.py passes the decky event
emitter; tests collect into a list); ``status_socket_path`` None means
``status_client.default_socket_path()``.
"""

import json
import logging

from autostart import AutostartManager, GameModeSessionProbe
from launchjson import LaunchJsonWatcher
from plugin_state import PluginStateStore
from status_client import StatusPoller
from supervisor import GameModeSupervisor, StartOutcome, retry_advice

__all__ = [
    "EVENT_STATUS_CHANGED",
    "EVENT_STATE_CHANGED",
    "EVENT_NOTIFICATION",
    "CALLABLE_GET_STATE",
    "CALLABLE_START",
    "CALLABLE_STOP",
    "CALLABLE_SET_AUTOSTART",
    "CALLABLE_GET_NOTIFICATIONS",
    "CALLABLE_ACK_NOTIFICATION",
    "StateHub",
]

# The event names (namespaced vaultime_* — other plugins share the
# loader's global namespace; NEVER a bare global name).
EVENT_STATUS_CHANGED = "vaultime_status_changed"
EVENT_STATE_CHANGED = "vaultime_state_changed"
EVENT_NOTIFICATION = "vaultime_notification"

# The callable names the frontend calls via RPC (main.py exposes them).
CALLABLE_GET_STATE = "vaultime_get_state"
CALLABLE_START = "vaultime_start"
CALLABLE_STOP = "vaultime_stop"
CALLABLE_SET_AUTOSTART = "vaultime_set_autostart"
CALLABLE_GET_NOTIFICATIONS = "vaultime_get_notifications"
CALLABLE_ACK_NOTIFICATION = "vaultime_ack_notification"
CALLABLE_CONFIRM_LAUNCH_PIN = "vaultime_confirm_launch_pin"

# Internal-error outcome for the callables: a crash inside a callable
# returns this instead of raising — the RPC must never die.
_INTERNAL_ERROR = "internal_error"


def _dumps(obj) -> str:
    """Stable JSON text for change comparison (key order must not
    matter)."""
    return json.dumps(obj, sort_keys=True)


def _status_to_dict(model) -> dict | None:
    """The last-good VaultimeStatus as the EXACT nested dict Vaultime
    sent: every field the contract names, hidden entries keeping their
    null title, ms raw. Or None when no good status arrived yet."""
    if model is None:
        return None
    return {
        "version": model.version,
        "running": [
            {
                "title": game.title,
                "runtime_ms": game.runtime_ms,
                "active_ms": game.active_ms,
                "idle_ms": game.idle_ms,
            }
            for game in model.running
        ],
        "played_today_ms": model.played_today_ms,
        "played_recent_ms": model.played_recent_ms,
        "recent_days": model.recent_days,
        "key_waits": model.key_waits,
    }


def _result_to_dict(result) -> dict:
    """A SupervisorResult as the plain dict the callables return (enums
    -> .value strings). Preflight rides inside the SNAPSHOT (the
    preflight slice), NOT in this return."""
    return {
        "outcome": result.outcome.value,
        "exit_code": result.exit_code,
        "detail": result.detail,
        "blocked_by": list(result.blocked_by),
    }


class _StateHubAutostartManager(AutostartManager):
    """Autostart manager with a hub callback after each session refresh.

    An adopted unit can exit while ``on_load`` is still establishing the
    first Game Mode session.  The hub buffers that exit and uses this hook
    to deliver it once a ready session makes notification attribution
    possible.  The manager's own refresh loop calls this override too, so
    the flush does not depend on a later unit exit or a poller tick.
    """

    def __init__(self, *, on_session_observation, **kwargs):
        self._on_session_observation = on_session_observation
        super().__init__(**kwargs)

    async def refresh(self) -> None:
        await super().refresh()
        if self.can_notify and self._on_session_observation is not None:
            self._on_session_observation()


class StateHub:
    """Wires the poller + watcher + supervisor into ONE snapshot + events.

    Construction (all keyword-only):

    - ``home`` / ``uid`` — the player's home and uid (Decky backends run
      as the player): forwarded to the default supervisor and the watcher.
    - ``status_socket_path`` — None means ``default_socket_path()``.
    - ``supervisor`` — injectable for tests (pass one built with a fake
      subprocess_runner); None builds the default
      ``GameModeSupervisor(home=home, uid=uid)`` WITH the exit callback
      wired (``on_unit_exit`` — the supervisor's docstring names Piece 8
      as its consumer).
    - ``emit`` — injected ``emit(event_name: str, payload: dict)``; None
      means headless (events are logged and dropped).
    - ``poller_interval_s`` / ``watcher_interval_s`` — the loops' cadence
      (the modules' own defaults: 2.5 s / 3.0 s).
    - ``state_store`` — plugin-owned persistent settings/runtime state.  If
      omitted, an in-memory store is used (useful for headless tests).
    - ``session_probe`` — optional read-only Game Mode probe.  Supplying it
      enables the autostart coordinator; tests must inject a fake probe.
    - ``autostart_interval_s`` — autostart/session probe cadence.
    - ``logger`` — optional ``logging.Logger`` (injected, no decky
      import).
    """

    def __init__(
        self,
        *,
        home,
        uid: int,
        status_socket_path: str | None = None,
        supervisor=None,
        emit=None,
        poller_interval_s: float = 2.5,
        watcher_interval_s: float = 3.0,
        state_store: PluginStateStore | None = None,
        session_probe: GameModeSessionProbe | None = None,
        autostart_interval_s: float = 2.0,
        logger: logging.Logger | None = None,
        launch_pin=None,
    ) -> None:
        self._logger = logger
        self._launch_pin = launch_pin  # optional LaunchPin.PinStore
        self._emit = emit
        self._state = state_store if state_store is not None else PluginStateStore(logger=logger)
        self._autostart = None
        self._start_source = "manual"
        self._stop_in_progress = False
        # A successful manual Stop remains expected until the unit's exit
        # callback arrives.  The boolean is deliberately not tied to the
        # duration of supervisor.stop(): systemctl can return before the
        # unit's wait task reports its final status.
        self._expected_stop = False
        self._stop_exit_observed = False
        # Explicit manual starts end the previous Stop's suppression.  This
        # also lets persisted suppression from an earlier backend restart be
        # honoured without suppressing a crash from a newer manual run.
        self._manual_start_since_stop = False
        self._last_exit_notification = None
        # An adopted-unit exit can arrive before the first ready session
        # observation.  Keep one result (and its source/key) until flush.
        self._pending_exit = None
        self._pending_exit_source = "manual"
        self._pending_exit_key = None
        self._load_report = None  # LoadReport | None, set by on_load()
        self._last_preflight = None  # Preflight | None, last start()'s run
        # The poll outcome last reported via state_changed: the outcome
        # fires ONLY when it changes (the first result counts).
        self._last_reported_outcome = None

        if supervisor is None:
            # Default: the real supervisor, with the exit callback wired.
            supervisor = GameModeSupervisor(
                home=str(home),
                uid=uid,
                logger=logger,
                on_exit=self.on_unit_exit,
                launch_pin=self._launch_pin,
            )
        self._supervisor = supervisor

        self._poller = StatusPoller(
            status_socket_path,  # None -> status_client.default_socket_path()
            interval_s=poller_interval_s,
            logger=logger,
            on_update=self._on_poll_update,
            on_outcome=self._on_poll_outcome,
        )
        self._watcher = LaunchJsonWatcher(
            backend_home=home,
            interval_s=watcher_interval_s,
            logger=logger,
            on_update=self._on_watcher_change,
        )
        if session_probe is not None:
            # The probe is explicitly injected: production main.py supplies the
            # real read-only systemd probe, while tests supply a fake.  No
            # hidden real systemctl call can occur in a headless hub test.
            self._autostart = _StateHubAutostartManager(
                probe=session_probe,
                settings=self._state,
                start=self._call_start_autostart,
                is_running=lambda: bool(self._supervisor.running),
                on_failure=self._on_autostart_failure,
                interval_s=autostart_interval_s,
                logger=logger,
                on_session_observation=self._flush_pending_exit,
            )
        # Change-detection bookkeeping: the unit slice as of the last
        # emitted snapshot — the per-tick reconciliation safety net
        # (see _reconcile_unit) compares against it.
        self._last_unit_json = _dumps(self._unit_slice())

    # -- lifecycle ---------------------------------------------------------

    async def on_load(self):
        """Orphan handling FIRST (Piece 7's path), before anything else:
        delegates to ``supervisor.on_load()``, stores the report for the
        snapshot, fires state_changed. Returns the LoadReport. The
        supervisor's on_load never raises for runtime failures (Piece 7's
        top-level guard makes the promise structural), so this stays a
        pure relay."""
        report = await self._supervisor.on_load()
        self._load_report = report
        if self._autostart is not None:
            # Orphan adoption has already happened, so this cannot second-start
            # a healthy tracker.  The refresh hook flushes an adopted-unit exit
            # buffered while the first session observation was not ready.
            await self._autostart.refresh()
            self._flush_pending_exit()
        self._emit_state_changed()
        return report

    async def start_tasks(self) -> None:
        """Start the poller + watcher. The unit task is NOT touched:
        on_load() already adopted any orphaned unit before this runs."""
        await self._poller.start()
        await self._watcher.start()
        if self._autostart is not None:
            await self._autostart.start()

    async def stop_tasks(self) -> None:
        """Stop the poller + watcher.

        UNLOAD DECISION (documented, deliberate): this does NOT stop the
        systemd unit — the tracker keeps counting through a Decky
        restart, and the fresh backend ADOPTS it via on_load() (exactly
        Piece 7's path). Stopping the unit here would throw away a
        healthy counting session; and cancelling the supervisor's task
        would not even stop the unit (only systemctl stop does). Both
        loops are idempotent to (re)start/stop."""
        if self._autostart is not None:
            await self._autostart.stop()
        await self._poller.stop()
        await self._watcher.stop()

    # -- the snapshot --------------------------------------------------------

    def get_state(self) -> dict:
        """The WHOLE snapshot: one JSON-serializable dict (``json.dumps``
        works: enums -> .value strings, dataclasses -> plain dicts). The
        hub only relays + serializes — ms stay raw ms, formatting is the
        QAM panel's job (Pieces 9/10)."""
        last_exit = self._supervisor.last_exit
        return {
            "setup": self._setup_slice(),
            "unit": self._unit_slice(),
            "status": _status_to_dict(self._poller.last_status),
            "poll": self._poll_slice(),
            "preflight": self._preflight_slice(),
            "load": self._load_slice(),
            "settings": self._settings_slice(),
            "advice": retry_advice(last_exit) if last_exit is not None else "",
        }

    def _settings_slice(self) -> dict:
        """Plugin-owned preferences; never Vaultime's own configuration.

        ``state_read_only``/``state_error`` mirror the store so the QAM can
        surface a persistence failure instead of silently dropping toggles.
        """
        return {
            "autostart": bool(self._state.autostart),
            "state_read_only": bool(self._state.read_only),
            "state_error": self._state.error,
        }

    def _setup_slice(self) -> dict:
        """launch.json state; None-safe before the watcher's first tick
        (state None = not read yet, distinct from "missing")."""
        read = self._watcher.last_read
        if read is None:
            return {"state": None, "version": None, "path": None, "pin": None}
        info = read.info
        pin_state = None
        if info is not None and self._launch_pin is not None:
            try:
                pin_state, _ = self._launch_pin.check(info.path, info.version)
            except Exception:  # noqa: BLE001 — a pin check must not break the snapshot
                pin_state = None
        return {
            "state": read.state.value,
            "version": info.version if info is not None else None,
            "path": info.path if info is not None else None,
            "pin": pin_state,
        }

    def _unit_slice(self) -> dict:
        sup = self._supervisor
        last_exit = sup.last_exit
        return {
            "running": bool(sup.running),
            "adopted": bool(sup.adopted),
            "last_exit": None
            if last_exit is None
            else {
                "outcome": last_exit.outcome.value,
                "exit_code": last_exit.exit_code,
                "detail": last_exit.detail,
            },
        }

    def _poll_slice(self) -> dict:
        result = self._poller.last_result
        return {
            "outcome": result.outcome.value if result is not None else None,
            "consecutive_failures": self._poller.consecutive_failures,
        }

    def _preflight_slice(self) -> dict | None:
        pf = self._last_preflight
        if pf is None:
            return None
        return {
            "ok": pf.ok,
            "results": [
                {
                    "name": result.name.value,
                    "state": result.state.value,
                    "predicted_exit": result.predicted_exit,
                    "detail": result.detail,
                    "display": result.display,
                    "free_hint": result.free_hint,
                }
                for result in pf.results
            ],
        }

    def _load_slice(self) -> dict | None:
        report = self._load_report
        if report is None:
            return None
        return {"action": report.action.value, "detail": report.detail}

    # -- event emission -------------------------------------------------------

    def _emit_event(self, event_name: str, payload: dict) -> None:
        """Callback-safe emit (house style — every other module guards
        its callbacks the same way): a misbehaving emitter must never
        kill the poll/watch loops or the callables."""
        if self._emit is None:
            if self._logger is not None:
                self._logger.debug(
                    "vaultime hub: no emitter injected; dropping %s", event_name
                )
            return
        try:
            self._emit(event_name, payload)
        except Exception:  # noqa: BLE001 — the loops must survive
            if self._logger is not None:
                self._logger.exception(
                    "vaultime hub: emitter %r raised", self._emit
                )

    def _emit_state_changed(self) -> None:
        """Fire state_changed with the FULL current snapshot (the unit
        slice bookkeeping rides along, so the per-tick reconciliation
        never double-fires the same change)."""
        payload = self.get_state()
        self._last_unit_json = _dumps(payload["unit"])
        self._emit_event(EVENT_STATE_CHANGED, payload)

    # -- the wired callbacks (all exception-guarded by the poller/watcher/
    # supervisor themselves, so a raise here can never kill a loop) ----------

    def _on_poll_update(self, model) -> None:
        """StatusPoller on_update: every OK tick with a model.
        status_changed carries the nested dict; the snapshot picks the
        new status up live (get_state reads the poller)."""
        self._emit_event(EVENT_STATUS_CHANGED, {"status": _status_to_dict(model)})

    def _on_poll_outcome(self, result) -> None:
        """StatusPoller on_outcome: EVERY tick. Two things happen:

        - state_changed ONLY when the poll outcome CHANGED vs the last
          reported one (the first result counts as a change) — never on
          every identical tick (a failing streak must stay quiet);
        - the unit-slice reconciliation safety net (below)."""
        outcome = result.outcome
        changed = outcome is not self._last_reported_outcome
        self._last_reported_outcome = outcome
        if changed:
            self._emit_state_changed()
        self._reconcile_unit()
        # Fallback for session state changed outside the manager's refresh
        # hook (for example, a custom/injected coordinator).
        self._flush_pending_exit()

    def _on_watcher_change(self, read) -> None:
        """LaunchJsonWatcher on_update: change-only by construction (a
        state change, or path/version change while OK; the first read is
        the baseline and fires nothing)."""
        self._emit_state_changed()

    def _notify(
        self,
        *,
        kind: str,
        title: str,
        body: str,
        detail: str = "",
        action_needed: bool = False,
    ) -> None:
        """Persist a notification and emit it when a frontend is listening.

        The outbox entry remains even when the emitter is absent or the
        frontend has not connected yet; the frontend acknowledges it after
        displaying the toast.
        """
        item = self._state.add_notification(
            kind=kind, title=title, body=body, detail=detail, action_needed=action_needed
        )
        if item is None:
            if self._logger is not None:
                self._logger.error(
                    "vaultime hub: could not persist notification: %s",
                    self._state.error or "unknown persistence error",
                )
            return
        self._emit_event(EVENT_NOTIFICATION, item)

    def _on_autostart_failure(self, result: dict) -> None:
        """Report a failed automatic start. A changed-binary pin is a
        user action, not a Vaultime failure: say so plainly and point
        at the confirmation, never at launch.json internals."""
        if result.get("outcome") == "pin_changed":
            self._notify(
                kind="autostart_failed",
                title="Vaultime was updated",
                body="A new version of Vaultime was found. Confirm it in the "
                "QAM panel to start counting again.",
                action_needed=True,
            )
            return
        detail = str(result.get("detail") or "")
        self._notify(
            kind="autostart_failed",
            title="Vaultime did not start",
            body=detail or "Autostart could not start Vaultime. Open the QAM panel for details.",
        )

    def _on_unexpected_exit(self, result) -> None:
        """Report an abnormal unit exit without claiming a clean exit was a crash."""
        self._notify(
            kind="unexpected_exit",
            title="Vaultime stopped unexpectedly",
            body="Vaultime exited with an error or signal. Open the QAM panel for details.",
            detail=result.detail,
        )

    @staticmethod
    def _exit_notification_key(result, source: str) -> tuple:
        return (result.outcome.value, result.exit_code, result.detail, source)

    def _persisted_stop_suppressed(self) -> bool:
        """Whether this ready session still has a persisted manual Stop.

        A manual start starts a new run and ends that suppression.  Without
        this distinction, a persisted Stop from an earlier backend could
        hide every later crash from the new run.
        """
        if self._manual_start_since_stop or self._autostart is None:
            return False
        if not self._autostart.can_notify:
            return False
        session_id = self._autostart.current_session_id
        return bool(session_id and self._state.is_suppressed(session_id))

    def _clear_pending_exit(self) -> None:
        self._pending_exit = None
        self._pending_exit_source = "manual"
        self._pending_exit_key = None

    def _buffer_pending_exit(self, result) -> None:
        """Retain one adopted-unit exit until session attribution is ready."""
        key = self._exit_notification_key(result, self._start_source)
        if key == self._pending_exit_key:
            return
        self._pending_exit = result
        self._pending_exit_source = self._start_source
        self._pending_exit_key = key

    def _flush_pending_exit(self) -> None:
        """Deliver a buffered adopted-unit exit once it can be attributed."""
        if (
            self._pending_exit is None
            or self._autostart is None
            or not self._autostart.can_notify
            or self._stop_in_progress
            or self._expected_stop
        ):
            return
        if self._persisted_stop_suppressed():
            self._clear_pending_exit()
            return
        result = self._pending_exit
        source = self._pending_exit_source
        self._clear_pending_exit()
        self._process_unit_exit(result, source)

    def _process_unit_exit(self, result, source: str) -> None:
        """Apply the normal notification policy to an attributable exit."""
        outcome = result.outcome
        if (
            source == "autostart"
            and outcome is StartOutcome.RETRY_SOON
            and self._autostart.defer_retry()
        ):
            # The coordinator will retry once.  Do not notify for the first
            # transient exit; a repeated exit 15 reaches the normal path below.
            return
        is_startup_refusal = outcome in (
            StartOutcome.PREFLIGHT_BLOCKED,
            StartOutcome.LAUNCH_JSON_NOT_OK,
            StartOutcome.REFUSED_NO_DATA_FOLDER,
            StartOutcome.REFUSED_DB_RESTORE,
            StartOutcome.REFUSED_NO_SESSION_BUS,
            StartOutcome.REFUSED_WRONG_DISPLAY,
            StartOutcome.RETRY_SOON,
        )
        if source == "autostart" and (
            is_startup_refusal
            or (outcome is StartOutcome.START_ERROR)
        ):
            notification_key = self._exit_notification_key(result, source)
            if notification_key != self._last_exit_notification:
                self._last_exit_notification = notification_key
                self._on_autostart_failure(_result_to_dict(result))
            return
        if outcome in (StartOutcome.FAILED, StartOutcome.UNKNOWN_EXIT, StartOutcome.START_ERROR):
            notification_key = self._exit_notification_key(result, source)
            if notification_key != self._last_exit_notification:
                self._last_exit_notification = notification_key
                self._on_unexpected_exit(result)

    def on_unit_exit(self, result) -> None:
        """Relay a unit exit and notify only for actionable abnormal outcomes.

        Exit code 0 is Vaultime's documented normal-end result (including a
        signal or gamescope ending), and exit 13 means another healthy tracker
        is already counting.  Neither is called a crash.  Status-socket
        failures are deliberately not consulted here.

        A successful manual Stop keeps its expected-exit guard until this
        callback observes the unit ending.  An adopted-unit abnormal exit
        arriving before the first ready session is buffered instead of being
        silently discarded; the autostart refresh hook flushes it later.
        """
        self._emit_state_changed()
        if self._stop_in_progress:
            # The exit belongs to the stop in flight.  Remember it so a
            # successful stop does not also leave a stale guard behind.
            self._stop_exit_observed = True
            return
        if self._expected_stop:
            # systemctl may have returned before the unit's wait callback.
            # Consume the matching exit, including a normal exit 0, silently.
            self._expected_stop = False
            self._clear_pending_exit()
            return
        if self._persisted_stop_suppressed():
            # This also covers a late exit after a backend restart, where the
            # in-memory expected-stop guard no longer exists.
            self._clear_pending_exit()
            return
        if self._autostart is None:
            return
        if not self._autostart.can_notify:
            if (
                bool(getattr(self._supervisor, "adopted", False))
                and result.outcome
                in (StartOutcome.FAILED, StartOutcome.UNKNOWN_EXIT, StartOutcome.START_ERROR)
            ):
                self._buffer_pending_exit(result)
            return
        self._flush_pending_exit()
        self._process_unit_exit(result, self._start_source)

    def _reconcile_unit(self) -> None:
        """Safety net, run on every poller tick: if the unit slice
        changed since the last emitted snapshot (the unit ended between
        ticks and on_exit did not deliver — e.g. an injected supervisor
        the hub did not wire), fire state_changed. With the hub-owned
        supervisor the on_exit wiring fires first and this finds nothing
        changed: no double event (the emitted-snapshot bookkeeping
        dedupes)."""
        if _dumps(self._unit_slice()) != self._last_unit_json:
            self._emit_state_changed()

    # -- the callable bodies (NEVER raise: the RPC must not die) --------------

    async def call_confirm_launch_pin(self) -> dict:
        """Body of ``vaultime_confirm_launch_pin``: the user saw the
        changed-binary warning in the QAM and accepts the current
        ``launch.json`` binary as the new pin. Never raises."""
        try:
            read = self._watcher.last_read
            if read is None or read.info is None:
                return {"ok": False, "detail": "no launch.json binary to pin yet"}
            if self._launch_pin is None:
                return {"ok": False, "detail": "launch pinning is not enabled"}
            if self._launch_pin.pin_now(read.info.path, read.info.version):
                return {"ok": True, "detail": "new Vaultime binary confirmed"}
            return {"ok": False, "detail": "could not pin the current binary"}
        except Exception as exc:  # noqa: BLE001 — never raise out of a callable
            return {"ok": False, "detail": f"internal_error: {exc}"}

    async def call_start(self) -> dict:
        """Body of ``vaultime_start`` for a manual QAM start."""
        return await self._call_start("manual")

    async def _call_start_autostart(self) -> dict:
        """Internal start used by the autostart coordinator."""
        return await self._call_start("autostart")

    async def _call_start(self, source: str) -> dict:
        """Start through the supervisor, retaining the source for exit handling."""
        if source == "manual":
            # A new manual run is not the unit whose Stop was expected.  Do
            # not let an old guard suppress this run's later abnormal exit.
            self._expected_stop = False
            self._stop_exit_observed = False
            self._manual_start_since_stop = True
        previous_source = self._start_source
        self._start_source = source
        try:
            result = await self._supervisor.start()
        except Exception as exc:  # noqa: BLE001 — the RPC must not die
            self._start_source = previous_source
            return self._internal_error("start", exc)
        if result.outcome is StartOutcome.ALREADY_RUNNING:
            # Another start owns the unit task.  Do not let this caller's
            # source or deduplication state overwrite that run's metadata.
            self._start_source = previous_source
        else:
            self._last_exit_notification = None
        if result.preflight is not None:
            # The last start()'s preflight run is what the panel renders.
            self._last_preflight = result.preflight
        self._emit_state_changed()
        return _result_to_dict(result)

    async def call_stop(self) -> dict:
        """Stop manually, suppressing this session's autostart after success."""
        result = None
        error = None
        suppression_error = None
        stop_succeeded = False
        previous_expected_stop = self._expected_stop
        self._stop_exit_observed = False
        try:
            # Keep the guard set through the autostart lock and suppression
            # write: an exit can arrive during any of those awaits.
            self._stop_in_progress = True
            if self._autostart is not None:
                await self._autostart.pause()
            result = await self._supervisor.stop()
            stop_succeeded = result.outcome in (
                StartOutcome.STOPPED,
                StartOutcome.NOT_RUNNING,
            )
        except Exception as exc:  # noqa: BLE001 — the RPC must not die
            error = exc
        finally:
            if stop_succeeded:
                self._manual_start_since_stop = False
                # systemctl can return before the unit's wait callback.  Keep
                # the expected-stop guard until that callback is observed.
                self._expected_stop = not self._stop_exit_observed
            else:
                # A failed Stop must not create a new suppression.  Preserve
                # an older still-pending Stop unless its exit just arrived.
                self._expected_stop = (
                    previous_expected_stop and not self._stop_exit_observed
                )
            try:
                if self._autostart is not None:
                    try:
                        if stop_succeeded:
                            try:
                                await self._autostart.suppress_current()
                            except Exception as exc:  # noqa: BLE001 — stop already succeeded
                                suppression_error = str(exc)
                                if self._logger is not None:
                                    self._logger.warning(
                                        "vaultime hub: could not persist Stop suppression: %s",
                                        exc,
                                    )
                    finally:
                        self._autostart.resume()
            finally:
                if self._stop_exit_observed:
                    self._expected_stop = False
                self._stop_in_progress = False
        if error is not None:
            payload = self._internal_error("stop", error)
        else:
            payload = _result_to_dict(result)
        if suppression_error is not None:
            payload["suppression_error"] = suppression_error
            payload["detail"] = f"{payload.get('detail', '')} — warning: {suppression_error}"
        self._emit_state_changed()
        return payload

    async def call_set_autostart(self, enabled: bool) -> dict:
        """Persist the plugin's own autostart preference."""
        if not isinstance(enabled, bool):
            return {"ok": False, "detail": "autostart must be a boolean"}
        try:
            if not self._state.set_autostart(enabled):
                detail = self._state.error or "could not persist the autostart setting"
                return {"ok": False, "detail": detail}
            if self._autostart is not None:
                await self._autostart.setting_changed(enabled)
        except Exception as exc:  # noqa: BLE001 — RPC must not die
            if self._logger is not None:
                self._logger.warning("vaultime hub: set_autostart failed: %s", exc)
            return {"ok": False, "detail": f"could not save autostart: {exc}"}
        self._emit_state_changed()
        return {"ok": True, "autostart": enabled}

    async def call_get_notifications(self) -> list[dict]:
        """Return notifications not yet acknowledged by the Steam frontend."""
        try:
            return self._state.notifications()
        except Exception as exc:  # noqa: BLE001 — RPC must not die
            if self._logger is not None:
                self._logger.warning("vaultime hub: get_notifications failed: %s", exc)
            return []

    async def call_ack_notification(self, notification_id: str) -> dict:
        """Acknowledge one toast after the frontend has displayed it."""
        if not isinstance(notification_id, str) or not notification_id:
            return {"ok": False, "detail": "notification id must be a non-empty string"}
        try:
            acknowledged = self._state.ack_notification(notification_id)
            if acknowledged:
                return {"ok": True}
            error = self._state.error
            if error:
                return {"ok": False, "detail": f"could not acknowledge notification: {error}"}
            return {"ok": False, "detail": "notification not found"}
        except Exception as exc:  # noqa: BLE001 — RPC must not die
            if self._logger is not None:
                self._logger.warning("vaultime hub: ack_notification failed: %s", exc)
            return {"ok": False, "detail": f"could not acknowledge notification: {exc}"}

    async def call_get_state(self) -> dict:
        """Body of ``vaultime_get_state``: the whole snapshot. Never
        raises: a crash returns a minimal snapshot carrying the error
        detail (the RPC must not die)."""
        try:
            return self.get_state()
        except Exception as exc:  # noqa: BLE001 — the RPC must not die
            if self._logger is not None:
                self._logger.warning("vaultime hub: get_state failed: %s", exc)
            return {"detail": f"{_INTERNAL_ERROR}: {exc}"}

    def _internal_error(self, what: str, exc: Exception) -> dict:
        """The never-raise fallback for the start/stop callables: an
        internal_error outcome carrying the error, never an exception
        out of an RPC."""
        if self._logger is not None:
            self._logger.warning("vaultime hub: %s failed: %s", what, exc)
        return {
            "outcome": _INTERNAL_ERROR,
            "exit_code": None,
            "detail": f"vaultime {what} failed internally: {exc}",
            "blocked_by": [],
        }