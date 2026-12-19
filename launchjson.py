#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Clusters
#
# SHIPS WITH THE PLUGIN — backend launch.json reader/watcher for Vaultime's
# Game Mode tracker (Piece 4 / Milestone B). Python 3.12, stdlib only;
# deliberately NO 'import decky' (that name only exists inside
# PluginLoader) — an optional logging.Logger is injected by the caller.

"""Reader + watcher for Vaultime's ``launch.json``.

Every RELEASE Desktop-Mode start of Vaultime 0.9+ writes this one file
WHOLE, at ``~/.local/share/com.vaultime.app/launch.json``::

    {"path": "/home/deck/Vaultime.AppImage", "version": "0.9.0"}

``path`` is the program to start with ``--game-mode``; ``version`` is the
Vaultime that wrote the file. A missing file means the player never opened
Vaultime in Desktop Mode yet — the plugin must then show setup steps and
never invent a binary. The whole contract lives on the plugin-author docs
page: https://vaultime.org/docs/game-mode-plugins/

Trust model (hard rule, verbatim from the contract): "Any program of the
player's account may change this file, so the plugin must never run with
the root flag of plugin.json". This module therefore trusts the file ONLY
as "this is what we may start". It never opens, reads, execs or verifies
the file the path names — at most stat / executable-bit checks on it —
and it never bundles, downloads or updates Vaultime.

Scope: this module only ever READS this one file (launch.json); it never
touches the binary it names beyond the stat/executable-bit checks below.

Outcome classification (``LaunchState``):

- ``OK``             — file parsed + validated into ``LaunchInfo``
- ``MISSING``        — the file (or a directory on its path) is missing,
                       or vanished mid-read: the player hasn't opened
                       Vaultime in Desktop Mode (or it went away); the
                       QAM shows setup steps
- ``UNPARSABLE``     — not valid UTF-8/JSON, larger than
                       ``MAX_LAUNCH_JSON_BYTES`` (65536), not a JSON
                       object, or ``path``/``version`` missing or not
                       strings (unknown extra keys are tolerated)
- ``NOT_EXECUTABLE`` — ``path`` is not absolute, names no regular file,
                       or is not executable by the player

``read_launch_json`` never raises for these — it always returns a
``LaunchRead`` with a short detail.
"""

import asyncio
import dataclasses
import enum
import json
import logging
import os
from pathlib import Path

__all__ = [
    "LaunchInfo",
    "LaunchState",
    "LaunchRead",
    "MAX_LAUNCH_JSON_BYTES",
    "DEFAULT_INTERVAL_S",
    "default_launch_json_path",
    "read_launch_json",
    "LaunchJsonWatcher",
]

# Where Vaultime writes launch.json, relative to the player's home.
_LAUNCH_JSON_RELPATH = (".local", "share", "com.vaultime.app", "launch.json")

# Hard size cap: a larger file is UNPARSABLE and is never read in whole.
MAX_LAUNCH_JSON_BYTES = 65536

# Default cadence of the watcher poll loop (the QAM wants a live flip).
DEFAULT_INTERVAL_S = 3.0

# How much of a named path goes into a LaunchRead detail (diagnosis only).
_PATH_PREVIEW_LIMIT = 120


@dataclasses.dataclass(frozen=True)
class LaunchInfo:
    """What launch.json says we may start: the program to run with
    ``--game-mode`` and the Vaultime version that wrote the file."""

    path: str
    version: str


class LaunchState(enum.Enum):
    """How one launch.json read ended."""

    OK = "ok"
    MISSING = "missing"
    UNPARSABLE = "unparsable"
    NOT_EXECUTABLE = "not_executable"


@dataclasses.dataclass(frozen=True)
class LaunchRead:
    """One read's classification: the state plus — when OK — the parsed
    model, and a short diagnostic detail otherwise."""

    state: LaunchState
    info: LaunchInfo | None = None
    detail: str = ""

    @property
    def good(self) -> bool:
        """True only for a fully parsed, validated read."""
        return self.state is LaunchState.OK


def _launch_json_path(backend_home: str | Path) -> str:
    """``<backend_home>/.local/share/com.vaultime.app/launch.json``."""
    return os.path.join(str(backend_home), *_LAUNCH_JSON_RELPATH)


def default_launch_json_path() -> str:
    """``<player home>/.local/share/com.vaultime.app/launch.json``. The
    backend runs as the player (deck), so ``~`` IS the player's home —
    never hardcode /home/deck. Callers can always pass an explicit
    ``backend_home`` to ``read_launch_json`` instead (tests do)."""
    return _launch_json_path(os.path.expanduser("~"))


# ------------------------------------------------------------- parsing ---


class _BadLaunchJson(Exception):
    """Internal: a strict-validation failure with a short message."""


def _short(text: str) -> str:
    """At most ~120 characters, for diagnosis only."""
    if len(text) <= _PATH_PREVIEW_LIMIT:
        return text
    return text[:_PATH_PREVIEW_LIMIT] + "…"


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise _BadLaunchJson(message)


def _require_str(obj: dict, key: str) -> str:
    _require(key in obj, f'"{key}": missing')
    value = obj[key]
    _require(isinstance(value, str), f'"{key}": expected str, got {type(value).__name__}')
    return value


def _parse_launch_json(data: bytes) -> LaunchInfo:
    """Strict validation of the file contents. Unknown EXTRA keys are
    tolerated (the contract may grow); wrong types / missing keys are not."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _BadLaunchJson(f"not valid UTF-8: {exc}") from exc
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise _BadLaunchJson(f"not valid JSON: {exc}") from exc
    _require(
        isinstance(parsed, dict),
        f"JSON is not an object: got {type(parsed).__name__}",
    )
    return LaunchInfo(
        path=_require_str(parsed, "path"),
        version=_require_str(parsed, "version"),
    )


def _logged(
    logger: logging.Logger | None,
    read: LaunchRead,
    level: str,
) -> LaunchRead:
    """Log every non-OK read (OK stays silent), then pass it through."""
    if logger is not None and read.state is not LaunchState.OK:
        getattr(logger, level)(
            "vaultime launch.json %s: %s", read.state.value, read.detail
        )
    return read


def read_launch_json(
    backend_home: str | Path,
    *,
    logger: logging.Logger | None = None,
) -> LaunchRead:
    """Read + strictly validate ``launch.json`` under ``backend_home``.

    Never raises for file-level outcomes — always returns a ``LaunchRead``
    (see the module docstring for the states). ``logger`` (an optional
    ``logging.Logger``) gets a line for every non-OK read: MISSING at
    debug (the normal pre-first-launch state), UNPARSABLE and
    NOT_EXECUTABLE at warning.

    The file named by ``info.path`` is only ever stat'ed / executable-bit
    checked — never opened, read, exec'ed or verified (trust model above).
    """
    path = _launch_json_path(backend_home)

    # -- the file itself: missing anywhere up the path -> MISSING --------
    try:
        st = os.stat(path)
    except OSError as exc:
        # FileNotFoundError (no file, or a missing parent directory),
        # NotADirectoryError (a component is a regular file), broken
        # symlink, PermissionError ... all "we cannot see it": MISSING,
        # never a crash.
        return _logged(
            logger,
            LaunchRead(LaunchState.MISSING, detail=f"cannot stat launch.json: {exc}"),
            "debug",
        )
    if st.st_size > MAX_LAUNCH_JSON_BYTES:
        return _logged(
            logger,
            LaunchRead(
                LaunchState.UNPARSABLE,
                detail=(
                    f"launch.json too large: {st.st_size} bytes "
                    f"(limit {MAX_LAUNCH_JSON_BYTES})"
                ),
            ),
            "warning",
        )
    try:
        # Read at most cap+1 bytes: a file that grew past the cap between
        # stat and read is caught below without ever reading it in whole.
        with open(path, "rb") as fh:
            data = fh.read(MAX_LAUNCH_JSON_BYTES + 1)
    except OSError as exc:
        # The stat race: the file vanished (or turned into a directory)
        # between stat and read. Never crash: MISSING.
        return _logged(
            logger,
            LaunchRead(
                LaunchState.MISSING, detail=f"launch.json vanished while reading: {exc}"
            ),
            "debug",
        )
    if len(data) > MAX_LAUNCH_JSON_BYTES:
        return _logged(
            logger,
            LaunchRead(
                LaunchState.UNPARSABLE,
                detail=(
                    f"launch.json too large: over {MAX_LAUNCH_JSON_BYTES} bytes"
                ),
            ),
            "warning",
        )

    # -- strict content validation ----------------------------------------
    try:
        info = _parse_launch_json(data)
    except _BadLaunchJson as exc:
        return _logged(
            logger, LaunchRead(LaunchState.UNPARSABLE, detail=str(exc)), "warning"
        )

    # -- the named program: stat / executable-bit ONLY --------------------
    # (never open/read/exec/verify it — trust model above)
    if not os.path.isabs(info.path):
        return _logged(
            logger,
            LaunchRead(
                LaunchState.NOT_EXECUTABLE,
                detail=f'"path" is not absolute: {_short(info.path)!r}',
            ),
            "warning",
        )
    try:
        is_file = os.path.isfile(info.path)
        executable = os.access(info.path, os.X_OK)
    except (OSError, ValueError):
        # A pathological path (e.g. an embedded NUL byte) cannot be
        # checked at all — still NOT_EXECUTABLE, never a crash.
        return _logged(
            logger,
            LaunchRead(
                LaunchState.NOT_EXECUTABLE,
                detail=f"named path cannot be checked: {_short(info.path)!r}",
            ),
            "warning",
        )
    if not is_file:
        return _logged(
            logger,
            LaunchRead(
                LaunchState.NOT_EXECUTABLE,
                detail=f'"path" names no regular file: {_short(info.path)!r}',
            ),
            "warning",
        )
    if not executable:
        return _logged(
            logger,
            LaunchRead(
                LaunchState.NOT_EXECUTABLE,
                detail=f'"path" is not executable by the player: {_short(info.path)!r}',
            ),
            "warning",
        )
    return _logged(logger, LaunchRead(LaunchState.OK, info=info), "debug")


# ------------------------------------------------------------- watcher ---


class LaunchJsonWatcher:
    """Watches ``launch.json`` on an interval and keeps the latest
    ``LaunchRead``, so the QAM panel can flip to ready live.

    By construction there is exactly ONE read outstanding at any time:
    each tick runs one ``read_launch_json`` to completion (or
    cancellation) before the next. ``read_launch_json`` never raises for
    file-level outcomes, so the loop only ever ends via ``stop()`` or
    task cancellation.

    Non-blocking reads: the file read runs in a worker thread
    (``asyncio.to_thread``), so even a stalled disk can never block the
    event loop for more than the thread hop itself — the loop only ever
    awaits the hop, never the I/O.

    Surface (what Piece 8 wires into Decky callables/events):

    - ``LaunchJsonWatcher(backend_home=None, *, interval_s=3.0,
      logger=None, on_update=None)`` — ``backend_home`` None means the
      player's home (``os.path.expanduser("~")``, resolved once at
      construction); ``on_update(read)`` fires ONLY on a change: a state
      change, or a ``path``/``version`` change while OK. The first read
      is the baseline: it fires no callback (the QAM reads ``last_read``
      for its initial state).
    - ``await start()`` / ``await stop()`` — stop cancels promptly and
      waits for the task; calling stop() on a stopped watcher is a
      no-op. A cancelled in-flight read is read-only and harmless: its
      result is simply discarded and the loop runs no further tick.
    - ``last_read`` (``LaunchRead | None`` — the most recent read, or
      None before the first tick finished), ``running`` (bool),
      ``backend_home`` / ``interval_s`` (the resolved values).
    """

    def __init__(
        self,
        backend_home: str | Path | None = None,
        *,
        interval_s: float = DEFAULT_INTERVAL_S,
        logger: logging.Logger | None = None,
        on_update=None,
    ) -> None:
        self._backend_home = (
            str(backend_home) if backend_home is not None else os.path.expanduser("~")
        )
        self._interval_s = interval_s
        self._logger = logger
        self._on_update = on_update
        self._task: asyncio.Task | None = None
        self._last_read: LaunchRead | None = None

    # -- state ----------------------------------------------------------

    @property
    def backend_home(self) -> str:
        return self._backend_home

    @property
    def interval_s(self) -> float:
        return self._interval_s

    @property
    def last_read(self) -> LaunchRead | None:
        """The most recent read, or None before the first tick finished."""
        return self._last_read

    @property
    def running(self) -> bool:
        """True while the watch task is alive."""
        return self._task is not None and not self._task.done()

    # -- lifecycle --------------------------------------------------------

    async def start(self) -> None:
        """Start watching. Idempotent: starting a running watcher is a
        no-op."""
        if self.running:
            return
        self._task = asyncio.create_task(
            self._run(), name="vaultime-launchjson-watcher"
        )

    async def stop(self) -> None:
        """Stop watching. Cancels the watch task and waits for it, so no
        orphan task is left behind. A read cancelled mid-flight is
        read-only: its result is discarded, nothing is left half-done.
        Idempotent."""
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

    # -- loop ---------------------------------------------------------------

    async def _run(self) -> None:
        while True:
            # One read at a time by construction: this tick's read
            # finishes (or is cancelled) before the next tick starts.
            read = await asyncio.to_thread(
                read_launch_json, self._backend_home, logger=self._logger
            )
            self._record(read)
            await asyncio.sleep(self._interval_s)

    def _record(self, read: LaunchRead) -> None:
        previous = self._last_read
        self._last_read = read
        # on_update fires ONLY on a change vs the previous read: a state
        # change, or path/version change while both reads are OK. The
        # first read is the baseline — no callback. A misbehaving
        # callback must not kill the watch loop: log and keep watching.
        if previous is not None and self._changed(previous, read):
            self._notify(self._on_update, read)

    @staticmethod
    def _changed(previous: LaunchRead, current: LaunchRead) -> bool:
        if previous.state is not current.state:
            return True
        # Same state: only an OK->OK change in what we may start counts.
        return current.state is LaunchState.OK and previous.info != current.info

    def _notify(self, callback, arg) -> None:
        if callback is None:
            return
        try:
            callback(arg)
        except Exception:  # noqa: BLE001 — the loop must survive
            if self._logger is not None:
                self._logger.exception(
                    "vaultime launch.json: callback %r raised", callback
                )