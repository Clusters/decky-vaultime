#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Clusters
#
# SHIPS WITH THE PLUGIN — Game Mode session probing and autostart coordination.
#
"""Start Vaultime when a Game Mode session becomes ready.

Decky's backend service starts at system boot, before Game Mode necessarily
exists.  This module therefore does NOT equate plugin initialization with a
Game Mode start.  It performs read-only probes of the player's systemd user
manager and the gamescope environment, and starts only after both are ready.

The actual Vaultime launch remains entirely in ``GameModeSupervisor``: this
module calls the hub's normal start path, which re-reads launch.json and runs
preflight immediately before every start.  It never detects games, writes
Vaultime settings, or starts a different program.

A Game Mode session is identified by the gamescope service invocation ID.
The environment-file timestamp/boot ID is a fallback for systemd versions
which do not expose an invocation ID.  Stop suppression is keyed by that
session ID, so a Decky backend restart cannot undo a manual Stop in the same
Game Mode session.

All subprocesses go through an injectable runner.  Tests must supply a fake;
production uses the same user-systemd environment construction as the
existing supervisor.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import time

from preflight import GAMESCOPE_ENV_FILENAME, parse_env_file
from supervisor import (
    RETRY_SOON_DELAY_S,
    default_subprocess_runner,
    make_systemd_env,
)

__all__ = [
    "GAMESCOPE_SERVICE",
    "GameModeSession",
    "GameModeSessionProbe",
    "AutostartManager",
]


GAMESCOPE_SERVICE = "gamescope-session.service"
_DEFAULT_INTERVAL_S = 2.0
_MAX_ENVIRONMENT_BYTES = 65536
_INACTIVE_STATES = {b"inactive", b"failed", b"activating", b"deactivating"}
_HEALTHY_START_OUTCOMES = {"started", "already_running", "already_counting"}


@dataclasses.dataclass(frozen=True)
class GameModeSession:
    """One read-only observation of the player's Game Mode session.

    ``known=False`` means systemd could not be queried confidently; callers
    must not interpret that as either Game Mode or Desktop Mode.  ``active``
    describes the gamescope service, while ``ready`` additionally requires a
    DISPLAY and a stable session ID.  ``id_is_invocation`` is false when ``id``
    is the environment-file fallback rather than a systemd InvocationID.
    """

    known: bool
    active: bool = False
    ready: bool = False
    id: str | None = None
    display: str | None = None
    # Directly constructed observations are treated as invocation-backed for
    # compatibility; the real probe explicitly marks fallback IDs.
    id_is_invocation: bool = dataclasses.field(default=True, compare=False)


class GameModeSessionProbe:
    """Read Game Mode readiness without changing any systemd or Vaultime state."""

    def __init__(
        self,
        *,
        uid: int,
        env=None,
        subprocess_runner=None,
        runtime_dir: str | None = None,
        boot_id_path: str = "/proc/sys/kernel/random/boot_id",
    ) -> None:
        self._uid = uid
        self._env = env
        self._runner = (
            subprocess_runner
            if subprocess_runner is not None
            else default_subprocess_runner
        )
        self._runtime_dir = runtime_dir
        self._boot_id_path = boot_id_path

    def _base_env(self):
        return self._env if self._env is not None else os.environ

    def _child_env(self) -> dict[str, str]:
        return make_systemd_env(self._uid, self._base_env())

    def _runtime_dir_path(self) -> str:
        return self._runtime_dir or self._child_env()["XDG_RUNTIME_DIR"]

    async def _systemctl(self, *args: str) -> tuple[int | None, bytes]:
        """Run one read-only systemctl probe, returning ``(code, stdout)``."""
        try:
            proc = await self._runner(
                "systemctl",
                "--user",
                *args,
                env=self._child_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _stderr = await proc.communicate()
            code = proc.returncode
            return (code if code is not None else -1), stdout or b""
        except asyncio.CancelledError:
            raise
        except Exception:
            # An unavailable user manager is unknown, not proof of Desktop Mode.
            return None, b""

    async def _invocation_id(self) -> str | None:
        code, stdout = await self._systemctl(
            "show", "-p", "InvocationID", "--value", GAMESCOPE_SERVICE
        )
        if code != 0:
            return None
        value = stdout.decode("utf-8", errors="replace").strip().splitlines()
        return value[0].strip() if value and value[0].strip() else None

    def _read_environment(self) -> tuple[str | None, int | None]:
        path = os.path.join(self._runtime_dir_path(), GAMESCOPE_ENV_FILENAME)
        try:
            with open(path, "rb") as fh:
                # fstat ties the fallback session ID to the same file descriptor
                # whose contents were read, even if gamescope replaces the file.
                stat = os.fstat(fh.fileno())
                raw = fh.read(_MAX_ENVIRONMENT_BYTES + 1)
            if len(raw) > _MAX_ENVIRONMENT_BYTES:
                return None, stat.st_mtime_ns
            display = parse_env_file(
                raw.decode("utf-8", errors="replace")
            ).get("DISPLAY")
            return display or None, stat.st_mtime_ns
        except (OSError, ValueError):
            return None, None

    def _boot_id(self) -> str:
        try:
            with open(self._boot_id_path, "r", encoding="utf-8") as fh:
                value = fh.read(128).strip()
            return value or "unknown-boot"
        except OSError:
            return "unknown-boot"

    def _fallback_session_id(self, modified_ns: int | None, display: str | None) -> str:
        # The environment file is rewritten by gamescope when a session starts.
        # Combining its mtime with boot ID gives a stable fallback across a
        # Decky backend restart without inventing a Vaultime session identifier.
        return f"{self._boot_id()}:{modified_ns or 0}:{display or 'no-display'}"

    async def probe(self) -> GameModeSession:
        """Return the current session observation; never raise for probe errors."""
        code, stdout = await self._systemctl("is-active", GAMESCOPE_SERVICE)
        state = stdout.strip()
        if code == 0 and state == b"active":
            invocation_id = await self._invocation_id()
            display, modified_ns = self._read_environment()
            session_id = invocation_id or self._fallback_session_id(
                modified_ns, display
            )
            return GameModeSession(
                known=True,
                active=True,
                ready=bool(display and session_id),
                id=session_id,
                display=display,
                id_is_invocation=invocation_id is not None,
            )
        if state in _INACTIVE_STATES:
            return GameModeSession(known=True, active=False)
        return GameModeSession(known=False)


class AutostartManager:
    """Coordinate autostart for a Game Mode session, with one exit-15 retry.

    ``start`` is the hub's normal start callable and returns its plain result
    dict.  ``is_running`` is the supervisor's single-flight/adoption state.
    ``on_failure`` receives a failed start result for notification delivery.
    The manager never stops Vaultime and never retries a crash in a loop.
    """

    def __init__(
        self,
        *,
        probe: GameModeSessionProbe,
        settings,
        start,
        is_running,
        on_failure,
        interval_s: float = _DEFAULT_INTERVAL_S,
        retry_delay_s: float = RETRY_SOON_DELAY_S,
        logger: logging.Logger | None = None,
    ) -> None:
        self._probe = probe
        self._settings = settings
        self._start_callback = start
        self._is_running = is_running
        self._on_failure = on_failure
        self._interval_s = interval_s
        self._retry_delay_s = retry_delay_s
        self._logger = logger
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._paused = False
        self._session_known = False
        self._session_active = False
        self._session_ready = False
        self._session_ending = False
        self._session_transition_confirmed = False
        self._current_session_id: str | None = None
        self._current_session_id_is_invocation = False
        self._attempted_session_id: str | None = None
        self._retry_due: float | None = None
        self._retry_attempted = False
        self._retry_exhausted = False
        self._last_failure_key = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def current_session_id(self) -> str | None:
        return self._current_session_id

    @property
    def can_notify(self) -> bool:
        """Whether an exit can be attributed to an active, ready Game Mode session."""
        return bool(
            self._session_known
            and self._session_active
            and self._session_ready
            and not self._session_ending
            and self._current_session_id
        )

    async def start(self) -> None:
        if self.running:
            return
        self._task = asyncio.create_task(self._run(), name="vaultime-autostart")

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _run(self) -> None:
        while True:
            try:
                await self.refresh()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — a probe must not kill the loop
                if self._logger is not None:
                    self._logger.warning("vaultime autostart: refresh failed: %s", exc)
            await asyncio.sleep(self._interval_s)

    async def pause(self) -> None:
        """Pause autostart while the user explicitly stops the tracker."""
        async with self._lock:
            self._paused = True

    def resume(self) -> None:
        self._paused = False

    def _reset_attempt_state(self) -> None:
        self._attempted_session_id = None
        self._retry_due = None
        self._retry_attempted = False
        self._retry_exhausted = False
        self._last_failure_key = None

    async def setting_changed(self, enabled: bool) -> None:
        """Refresh attempt bookkeeping without overriding Stop suppression.

        Toggling the preference is not an explicit per-session override: a
        manual Stop remains suppressed until a confirmed new Game Mode session.
        """
        async with self._lock:
            self._reset_attempt_state()

    def _update_session(self, session: GameModeSession) -> None:
        if not session.known:
            self._session_known = False
            self._session_active = False
            self._session_ready = False
            self._session_ending = True
            # An unknown probe is not a confirmed session transition.  Keep
            # the identity and all attempt/retry state for the next probe.
            return
        self._session_known = True
        if not session.active:
            self._session_active = False
            self._session_ready = False
            self._session_ending = True
            # Only a confirmed inactive observation permits the next active
            # observation to rotate a fallback identity or reset attempt state.
            self._session_transition_confirmed = True
            self._reset_attempt_state()
            return
        self._session_active = True
        self._session_ending = False

        rotate = False
        if session.id:
            if self._current_session_id is None:
                rotate = True
            elif self._session_transition_confirmed:
                rotate = True
            elif (
                session.id_is_invocation
                and self._current_session_id_is_invocation
                and session.id != self._current_session_id
            ):
                # A different valid InvocationID proves a new systemd
                # invocation even if no inactive probe was observed.
                rotate = True
            # A fallback ID never replaces a known identity while the service
            # remains active.  Likewise, fallback -> InvocationID is not proof
            # of a new invocation: it may just be recovery from a probe failure.
            # In particular, neither observation may reset retries or make Stop
            # suppression ineffective.

        if rotate:
            self._current_session_id = session.id
            self._current_session_id_is_invocation = session.id_is_invocation
            self._session_transition_confirmed = False
            self._reset_attempt_state()
        self._session_ready = session.ready

    async def refresh(self) -> None:
        """Probe once and make the session's attempt (plus one exit-15 retry)."""
        async with self._lock:
            session = await self._probe.probe()
            self._update_session(session)
            if not self._paused:
                await self._maybe_start()

    def defer_retry(self) -> bool:
        """Defer a retry-soon unit exit; return whether notification is suppressed.

        The first exit 15 schedules the one retry.  Once that retry has been
        used, a subsequent exit 15 is returned to the hub for notification.
        """
        if self._retry_due is not None:
            return True
        if self._retry_attempted:
            return False
        self._retry_due = time.monotonic() + self._retry_delay_s
        return True

    async def _maybe_start(self) -> None:
        if not self._session_ready or not self._current_session_id:
            return
        if not self._settings.autostart:
            return
        session_id = self._current_session_id
        if self._settings.is_suppressed(session_id):
            self._retry_due = None
            return
        # Exit 15 means another Vaultime is still quitting.  Give that specific
        # transient state one bounded retry instead of notifying and leaving the
        # user to discover it later.  A second retry_soon is reported below.
        # This must precede the attempted check: a STARTED unit can later exit
        # 15 and StateHub schedules its retry through defer_retry().
        if self._retry_due is not None:
            if time.monotonic() < self._retry_due:
                return
            self._retry_due = None
            self._retry_attempted = True
            self._attempted_session_id = None
        if self._attempted_session_id == session_id or self._retry_exhausted:
            return
        try:
            running = bool(self._is_running())
        except Exception as exc:  # noqa: BLE001 — never kill the probe loop
            if self._logger is not None:
                self._logger.warning("vaultime autostart: unit state failed: %s", exc)
            return
        if running:
            # An existing/manual/adopted tracker is healthy; do not start another.
            # This is a confirmed running unit, so it consumes the attempt.
            self._retry_due = None
            self._attempted_session_id = session_id
            self._last_failure_key = None
            return
        try:
            result = await self._start_callback()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — match the hub's never-raise RPC style
            result = {
                "outcome": "internal_error",
                "exit_code": None,
                "detail": f"vaultime autostart failed internally: {exc}",
                "blocked_by": [],
            }
        if not isinstance(result, dict):
            result = {
                "outcome": "internal_error",
                "exit_code": None,
                "detail": "vaultime autostart returned an invalid result",
                "blocked_by": [],
            }
        outcome = result.get("outcome")
        if outcome == "retry_soon" and not self._retry_attempted:
            self._retry_due = time.monotonic() + self._retry_delay_s
            return
        if outcome == "started":
            # Only a confirmed spawn consumes the session attempt.  In
            # particular, ALREADY_RUNNING can belong to a manual pre-spawn
            # start which has not passed preflight yet and must not do so.
            self._retry_due = None
            self._attempted_session_id = session_id
            self._last_failure_key = None
            return
        if outcome not in _HEALTHY_START_OUTCOMES:
            if outcome == "retry_soon" and self._retry_attempted:
                # The one retry has been used; do not turn it into a loop.
                self._retry_exhausted = True
            failure_key = (
                session_id,
                outcome,
                result.get("exit_code"),
                result.get("detail"),
            )
            if failure_key != self._last_failure_key:
                self._last_failure_key = failure_key
                try:
                    self._on_failure(result)
                except Exception as exc:  # noqa: BLE001 — notification must not kill probing
                    if self._logger is not None:
                        self._logger.warning("vaultime autostart: failure callback failed: %s", exc)

    async def suppress_current(self) -> None:
        """Persist Stop suppression for the current ready Game Mode session."""
        async with self._lock:
            previous_id = self._current_session_id if self.can_notify else None
            session = await self._probe.probe()
            self._update_session(session)
            session_id = None
            if session.active and session.ready and self._current_session_id:
                # Use the identity selected by _update_session.  A fallback
                # observation may have been ignored in favor of the known
                # InvocationID for this still-active service.
                session_id = self._current_session_id
            elif not session.known:
                # If systemd is temporarily unavailable, retain the last known
                # ready session rather than suppressing the next, different one.
                session_id = previous_id
            if session_id:
                self._current_session_id = session_id
                self._reset_attempt_state()
                self._attempted_session_id = session_id
                if not self._settings.suppress_session(session_id):
                    error = getattr(self._settings, "error", None) or "could not persist Stop suppression"
                    if self._logger is not None:
                        self._logger.error("vaultime autostart: %s", error)
                    raise RuntimeError(error)
