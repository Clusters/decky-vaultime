#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Clusters
#
# SHIPS WITH THE PLUGIN — plugin-owned persistent state.
#
"""Persistent settings and a small notification outbox for decky-vaultime.

This module deliberately knows nothing about Vaultime's data, configuration,
games, or sessions.  It stores only two kinds of plugin-owned data:

- ``settings.json``: the plugin's own autostart preference (default off).
- ``runtime.json``: per-Game-Mode Stop suppression and notifications which
  have not yet been acknowledged by the Steam frontend.

Decky provides ``DECKY_PLUGIN_SETTINGS_DIR`` and ``DECKY_PLUGIN_RUNTIME_DIR``
to plugin backends.  Tests and headless imports can omit either directory;
in that case the corresponding data remains in memory.  Writes are atomic so
a Decky restart cannot leave a half-written JSON document behind.

Only a genuinely missing file may be initialized with defaults.  Any other
read error, malformed JSON, or invalid JSON root makes the store read-only:
its in-memory defaults are not authoritative, and no later mutation may
overwrite the file we could not understand.  ``read_only``, ``degraded``, and
``error`` expose that condition to the backend.  The file is left untouched
so an operator can repair it and restart the backend.

The notification outbox is intentional: Decky backend events are fire-and-forget
for a frontend which has not connected yet.  A notification is retained until
the frontend acknowledges it, rather than being silently lost during boot.

Failure returns and the required StateHub integration
----------------------------------------------------
``set_autostart`` and ``ack_notification`` return ``False`` when a mutation
cannot be persisted.  ``suppress_session`` and ``clear_suppression`` return
``True`` for a successful mutation or harmless no-op and ``False`` on failure.
``add_notification`` returns the notification only when it was persisted, and
returns ``None`` on failure.  A failed mutation is rolled back in memory and
sets ``error``.  The boolean returns are additive for existing callers which
ignore them, but StateHub must not ignore them:

* ``StateHub._notify`` must check for ``None`` from ``add_notification`` and
  must not emit ``EVENT_NOTIFICATION`` in that case (log ``self._state.error``).
* ``StateHub.call_ack_notification`` must distinguish a missing ID (``False``
  with no store error) from a failed write (``False`` with
  ``self._state.error``) and include that error in its failure detail.
* ``StateHub.call_set_autostart`` already checks the boolean; its failure detail
  should include ``self._state.error``.  The suppression callers in
  ``AutostartManager.suppress_current`` and ``setting_changed`` must likewise
  check the boolean returns from ``suppress_session``/``clear_suppression``.
* For frontend visibility, StateHub can add ``state_read_only`` and
  ``state_error`` to its snapshot from ``self._state.read_only`` and
  ``self._state.error``.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import tempfile
import time
import uuid

__all__ = ["PluginStateStore"]


_MAX_NOTIFICATIONS = 20
_MAX_SUPPRESSED_SESSIONS = 32


def _default_settings() -> dict:
    return {"autostart": False}


def _default_runtime() -> dict:
    return {"suppressed_sessions": [], "notifications": []}


def _read_json(
    path: str | None, default: dict, logger: logging.Logger | None
) -> tuple[dict, str | None]:
    """Return ``(value, error)`` for one small JSON object.

    A missing file is the only error-free fallback.  For every other read or
    JSON error, return defaults for the in-memory representation together with
    an error which the store uses to disable writes.  In particular, callers
    must never interpret an unreadable existing file as an empty file.
    """
    if path is None:
        return copy.deepcopy(default), None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            value = json.load(fh)
    except FileNotFoundError as exc:
        # A broken symlink or another existing directory entry which cannot be
        # opened is not a genuinely absent state file.  Only a truly absent
        # path gets the error-free default fallback.
        if os.path.lexists(path):
            error = f"cannot read {path}: {exc}"
            if logger is not None:
                logger.warning("vaultime plugin state: %s", error)
            return copy.deepcopy(default), error
        return copy.deepcopy(default), None
    except (OSError, ValueError, TypeError) as exc:
        error = f"cannot read {path}: {exc}"
        if logger is not None:
            logger.warning("vaultime plugin state: %s", error)
        return copy.deepcopy(default), error
    if not isinstance(value, dict):
        error = f"cannot read {path}: JSON root is not an object"
        if logger is not None:
            logger.warning("vaultime plugin state: %s", error)
        return copy.deepcopy(default), error
    return value, None


def _write_json(path: str | None, value: dict, logger: logging.Logger | None) -> bool:
    """Atomically replace one JSON file; return whether it was persisted."""
    if path is None:
        return True  # in-memory-only store
    temporary = None
    succeeded = False
    try:
        directory = os.path.dirname(path)
        os.makedirs(directory, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".vaultime-state-", dir=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(value, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            # Durability, not just atomicity: without fsync a power loss
            # can roll back the rename even though replace succeeded.
            os.fsync(fh.fileno())
        os.replace(temporary, path)
        temporary = None
        # Flush the directory entry too, so the rename itself survives.
        try:
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass  # best-effort: the file fsync above is the main guarantee
        succeeded = True
    except (OSError, ValueError, TypeError) as exc:
        if logger is not None:
            logger.warning("vaultime plugin state: cannot write %s: %s", path, exc)
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
    return succeeded


class PluginStateStore:
    """Plugin-owned settings, Stop suppression, and pending notifications.

    All methods are synchronous and small; callers use them from the backend's
    asyncio loop.  An unreadable or malformed existing file fails closed: the
    store remains usable for reading its in-memory representation, but every
    mutating method reports failure instead of overwriting that file.  Write
    errors are reported by the mutator and by ``error``; they do not make an
    otherwise readable store permanently read-only, so a later retry is possible.
    """

    def __init__(
        self,
        *,
        settings_dir: str | None = None,
        runtime_dir: str | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._logger = logger
        self._settings_path = (
            os.path.join(settings_dir, "settings.json") if settings_dir else None
        )
        self._runtime_path = (
            os.path.join(runtime_dir, "runtime.json") if runtime_dir else None
        )
        self._read_error: str | None = None
        self._last_error: str | None = None
        self._settings, settings_error = _read_json(
            self._settings_path, _default_settings(), logger
        )
        self._runtime, runtime_error = _read_json(
            self._runtime_path, _default_runtime(), logger
        )

        # Validate the small, plugin-owned schema instead of trusting a stale or
        # hand-edited file.  Unknown keys are harmless and are left untouched.
        if not isinstance(self._settings.get("autostart"), bool):
            self._settings["autostart"] = False
        suppressed = self._runtime.get("suppressed_sessions")
        if not isinstance(suppressed, list):
            suppressed = []
        self._runtime["suppressed_sessions"] = [
            item for item in suppressed if isinstance(item, str) and item
        ][-_MAX_SUPPRESSED_SESSIONS:]
        notifications = self._runtime.get("notifications")
        if not isinstance(notifications, list):
            notifications = []
        self._runtime["notifications"] = [
            item
            for item in notifications
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        ][-_MAX_NOTIFICATIONS:]

        errors = [error for error in (settings_error, runtime_error) if error]
        if errors:
            # Fail the whole store closed.  This is deliberately stronger than
            # allowing writes to the healthy file: a caller cannot know which
            # file a future multi-file transaction might touch.
            self._read_error = "; ".join(errors)

    @property
    def settings_dir(self) -> str | None:
        """The directory this store persists under, or None when the
        store is in-memory only. Other plugin-owned files (e.g. the
        launch pin) must use this resolution, not re-derive it."""
        return os.path.dirname(self._settings_path) if self._settings_path else None

    @property
    def read_only(self) -> bool:
        """Whether an existing state file could not be safely read."""
        return self._read_error is not None

    @property
    def degraded(self) -> bool:
        """Whether a read or write error has been reported."""
        return self.read_only or self._last_error is not None

    @property
    def error(self) -> str | None:
        """The current read error, or the most recent mutation/write error."""
        return self._read_error or self._last_error

    @property
    def last_error(self) -> str | None:
        """Compatibility alias for :attr:`error`."""
        return self.error

    def _begin_mutation(self) -> bool:
        if self.read_only:
            return False
        # A missing ack ID is not a write error; clear an earlier operation's
        # error so StateHub can distinguish those two false returns.
        self._last_error = None
        return True

    def _persist(self, path: str | None, value: dict) -> bool:
        if self.read_only:
            return False
        try:
            succeeded = _write_json(path, value, self._logger)
        except Exception as exc:  # noqa: BLE001 — a failed write must roll back
            self._last_error = f"cannot write {path}: {exc}"
            if self._logger is not None:
                self._logger.warning("vaultime plugin state: %s", self._last_error)
            return False
        if not succeeded:
            self._last_error = f"cannot write {path}"
            return False
        self._last_error = None
        return True

    @property
    def autostart(self) -> bool:
        return bool(self._settings.get("autostart", False))

    def set_autostart(self, enabled: bool) -> bool:
        """Persist the autostart preference, rolling back on write failure."""
        if not self._begin_mutation():
            return False
        previous = copy.deepcopy(self._settings)
        self._settings["autostart"] = bool(enabled)
        if not self._persist(self._settings_path, self._settings):
            self._settings = previous
            return False
        return True

    def is_suppressed(self, session_id: str) -> bool:
        return bool(session_id) and session_id in self._runtime["suppressed_sessions"]

    def suppress_session(self, session_id: str) -> bool:
        """Suppress one session; return whether the resulting state is safe."""
        if not self._begin_mutation():
            return False
        if not session_id:
            return False
        sessions = self._runtime["suppressed_sessions"]
        if session_id in sessions:
            return True
        previous = copy.deepcopy(self._runtime)
        sessions.append(session_id)
        del sessions[: -_MAX_SUPPRESSED_SESSIONS]
        if not self._persist(self._runtime_path, self._runtime):
            self._runtime = previous
            return False
        return True

    def clear_suppression(self, session_id: str) -> bool:
        """Clear one suppression; return false if persistence failed."""
        if not self._begin_mutation():
            return False
        sessions = self._runtime["suppressed_sessions"]
        if session_id not in sessions:
            return True
        previous = copy.deepcopy(self._runtime)
        sessions.remove(session_id)
        if not self._persist(self._runtime_path, self._runtime):
            self._runtime = previous
            return False
        return True

    def add_notification(
        self,
        *,
        kind: str,
        title: str,
        body: str,
        detail: str = "",
        action_needed: bool = False,
    ) -> dict | None:
        """Persist and return a notification, or return ``None`` on failure."""
        if not self._begin_mutation():
            return None
        item = {
            "id": uuid.uuid4().hex,
            "kind": str(kind),
            "title": str(title),
            "body": str(body),
            "detail": str(detail),
            "action_needed": bool(action_needed),
            "created_at": int(time.time() * 1000),
        }
        previous = copy.deepcopy(self._runtime)
        notifications = self._runtime["notifications"]
        notifications.append(item)
        del notifications[: -_MAX_NOTIFICATIONS]
        if not self._persist(self._runtime_path, self._runtime):
            self._runtime = previous
            return None
        return copy.deepcopy(item)

    def notifications(self) -> list[dict]:
        return copy.deepcopy(self._runtime["notifications"])

    def ack_notification(self, notification_id: str) -> bool:
        """Acknowledge an ID; false means missing or not persisted.

        Use :attr:`error` to distinguish those cases: a missing ID has no new
        error, while a failed write has an error and restores the outbox.
        """
        if not self._begin_mutation():
            return False
        notifications = self._runtime["notifications"]
        remaining = [item for item in notifications if item.get("id") != notification_id]
        if len(remaining) == len(notifications):
            return False
        previous = copy.deepcopy(self._runtime)
        self._runtime["notifications"] = remaining
        if not self._persist(self._runtime_path, self._runtime):
            self._runtime = previous
            return False
        return True
