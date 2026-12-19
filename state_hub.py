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

Piece 8 wires the three long-lived pieces — ``status_client.StatusPoller``,
``launchjson.LaunchJsonWatcher``, ``supervisor.GameModeSupervisor`` — into
ONE JSON-serializable snapshot and two change events, so the QAM panel
(Pieces 9/10) only ever RENDERS what the backend emits and never computes
anything itself.

The surface (every name is namespaced ``vaultime_*`` — other plugins share
the loader's global namespace, so NEVER a bare global name):

Callables (the frontend calls them via RPC; the bodies are the hub's
``call_*`` methods, registered by main.py):

- ``vaultime_get_state`` -> ``call_get_state()``: the whole snapshot.
- ``vaultime_start``     -> ``call_start()``:    start the tracker unit.
- ``vaultime_stop``      -> ``call_stop()``:     stop the tracker unit.

Events (backend -> frontend, payloads are plain dicts):

- ``vaultime_status_changed`` — ``{"status": <nested dict>}`` on every
  poller update (every OK tick of the status socket).
- ``vaultime_state_changed`` — the FULL ``get_state()`` snapshot, on ANY
  change: unit start/stop/exit results (the hub wraps the supervisor
  calls so start()/stop() results also refresh the snapshot), on_load
  completion, launch.json watcher change, and poll-outcome CHANGE (not
  every tick — only when the poll outcome differs from the last reported
  one; the first result counts as a change).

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
     "advice":     retry_advice(last_exit) — "" when no advice applies}

Unload decision (documented, deliberate): ``stop_tasks()`` stops the
poller + watcher but does NOT stop the systemd unit — the tracker keeps
counting through a Decky restart, and the fresh backend ADOPTS it via
``on_load()`` (exactly Piece 7's path). Stopping the unit on unload would
throw away a healthy counting session.

Hard rule: the hub COMPUTES nothing — it only relays + serializes. The
single source of truth stays in the backend: the status socket, launch.json
and the unit are relayed exactly as they are (ms stay raw ms); all
formatting happens in the QAM panel (Pieces 9/10). Nothing is invented,
aggregated or reformatted here.

Test seams: ``supervisor`` is injectable (tests pass one built with a
fake subprocess_runner); ``emit`` is an injected callable
``emit(event_name: str, payload: dict)`` (main.py passes the decky event
emitter; tests collect into a list); ``status_socket_path`` None means
``status_client.default_socket_path()``.
"""

import json
import logging

from launchjson import LaunchJsonWatcher
from status_client import StatusPoller
from supervisor import GameModeSupervisor, retry_advice

__all__ = [
    "EVENT_STATUS_CHANGED",
    "EVENT_STATE_CHANGED",
    "CALLABLE_GET_STATE",
    "CALLABLE_START",
    "CALLABLE_STOP",
    "StateHub",
]

# The event names (namespaced vaultime_* — other plugins share the
# loader's global namespace; NEVER a bare global name).
EVENT_STATUS_CHANGED = "vaultime_status_changed"
EVENT_STATE_CHANGED = "vaultime_state_changed"

# The callable names the frontend calls via RPC (main.py registers them).
CALLABLE_GET_STATE = "vaultime_get_state"
CALLABLE_START = "vaultime_start"
CALLABLE_STOP = "vaultime_stop"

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
        logger: logging.Logger | None = None,
    ) -> None:
        self._logger = logger
        self._emit = emit
        self._load_report = None  # LoadReport | None, set by on_load()
        self._last_preflight = None  # Preflight | None, last start()'s run
        # The poll outcome last reported via state_changed: the outcome
        # fires ONLY when it changes (the first result counts).
        self._last_reported_outcome = None

        if supervisor is None:
            # Default: the real supervisor, with the exit callback wired.
            supervisor = GameModeSupervisor(
                home=str(home), uid=uid, logger=logger, on_exit=self.on_unit_exit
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
        self._emit_state_changed()
        return report

    async def start_tasks(self) -> None:
        """Start the poller + watcher. The unit task is NOT touched:
        on_load() already adopted any orphaned unit before this runs."""
        await self._poller.start()
        await self._watcher.start()

    async def stop_tasks(self) -> None:
        """Stop the poller + watcher.

        UNLOAD DECISION (documented, deliberate): this does NOT stop the
        systemd unit — the tracker keeps counting through a Decky
        restart, and the fresh backend ADOPTS it via on_load() (exactly
        Piece 7's path). Stopping the unit here would throw away a
        healthy counting session; and cancelling the supervisor's task
        would not even stop the unit (only systemctl stop does). Both
        loops are idempotent to (re)start/stop."""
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
            "advice": retry_advice(last_exit) if last_exit is not None else "",
        }

    def _setup_slice(self) -> dict:
        """launch.json state; None-safe before the watcher's first tick
        (state None = not read yet, distinct from "missing")."""
        read = self._watcher.last_read
        if read is None:
            return {"state": None, "version": None, "path": None}
        info = read.info
        return {
            "state": read.state.value,
            "version": info.version if info is not None else None,
            "path": info.path if info is not None else None,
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

    def _on_watcher_change(self, read) -> None:
        """LaunchJsonWatcher on_update: change-only by construction (a
        state change, or path/version change while OK; the first read is
        the baseline and fires nothing)."""
        self._emit_state_changed()

    def on_unit_exit(self, result) -> None:
        """The supervisor's on_exit: the awaited unit task ended (a
        start-spawned unit or an adopted orphan). Public so an INJECTED
        supervisor can be wired onto it too; the hub wires it itself when
        it builds the default supervisor."""
        self._emit_state_changed()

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

    async def call_start(self) -> dict:
        """Body of ``vaultime_start``. Awaits ``supervisor.start()``,
        captures any preflight run into the snapshot (preflight rides
        inside the SNAPSHOT, not the return), refreshes + fires
        state_changed, returns the SupervisorResult as a plain dict.
        Never raises: a crash returns the internal_error dict."""
        try:
            result = await self._supervisor.start()
        except Exception as exc:  # noqa: BLE001 — the RPC must not die
            return self._internal_error("start", exc)
        if result.preflight is not None:
            # The last start()'s preflight run is what the panel renders.
            self._last_preflight = result.preflight
        self._emit_state_changed()
        return _result_to_dict(result)

    async def call_stop(self) -> dict:
        """Body of ``vaultime_stop`` — same contract as ``call_start``,
        via ``supervisor.stop()``. Never raises."""
        try:
            result = await self._supervisor.stop()
        except Exception as exc:  # noqa: BLE001 — the RPC must not die
            return self._internal_error("stop", exc)
        self._emit_state_changed()
        return _result_to_dict(result)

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