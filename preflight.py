#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Clusters
#
# SHIPS WITH THE PLUGIN — Vaultime Game Mode PREFLIGHT suite (Piece 5 /
# Milestone B). Python 3.12, stdlib only; deliberately NO 'import decky'
# (that name only exists inside PluginLoader) — an optional logging.Logger
# is injected by the caller.

"""Preflight suite run before the backend starts Vaultime's Game Mode unit.

Piece 6 starts the tracker with

    systemd-run --user --unit=vaultime-game-mode --collect --wait \
        -p PartOf=graphical-session.target -p KillMode=mixed \
        --setenv=DISPLAY=<gamescope Xwayland> -- <path> --game-mode

Before that start, this suite runs a few cheap READ-ONLY checks, each
mapping to the Vaultime exit code it PREDICTS, so the QAM panel (Piece 10)
can show the player a human reason instead of a failed start.

Vaultime 0.9.1 exit codes (contract:
https://vaultime.org/docs/game-mode-plugins/):

    0   ok
    1   generic failure
    10  no data folder yet — "Vaultime never ran in Desktop Mode"
    11  database does not open (needs restore)
    12  no session bus
    13  another Vaultime is already running (already counting)
    14  DISPLAY is not gamescope's first Xwayland
    15  another Vaultime is still quitting (wait ~120 s, retry)

The checks (``CheckName``) and what they map to:

DATA_FOLDER
    ``<home>/.local/share/com.vaultime.app`` exists AND holds a
    database-looking file (``*.db`` / ``*.sqlite`` / ``*.sqlite3`` —
    Vaultime does NOT contractually name its database file, so the
    extension guess is all preflight has) -> PASS, else FAIL predicts 10.
    A database that exists but does not open is exit 11 — explicitly NOT
    checkable in preflight (only Vaultime can know whether the db needs
    restore; opening it is not a read-only peek).

SESSION_BUS
    the session bus socket is connectable -> PASS, else FAIL predicts 12.
    The address is ``DBUS_SESSION_BUS_ADDRESS`` when it is given in
    ``unix:path=...`` form, else ``<xdg_runtime_dir>/bus`` (Decky hands
    the backend neither variable; the default comes from /run/user/<uid>).
    The probe connects a FRESH AF_UNIX/SOCK_STREAM socket (~1 s timeout)
    and closes it again — D-Bus is NEVER spoken.

GAMESCOPE_DISPLAY
    ``$XDG_RUNTIME_DIR/gamescope-environment`` (plain KEY=VALUE lines,
    comments/blank lines/other keys tolerated) carries a DISPLAY -> PASS,
    else FAIL predicts 14. The PRESENCE of the file is the gamescope
    signal from outside; preflight passes the value through for
    ``--setenv=DISPLAY=...`` and does NOT judge it — Vaultime itself
    refuses a wrong display with 14.

DISK
    free space on the DATA FOLDER filesystem (never the AppImage's, never
    /tmp) >= AppImage size + ``APPIMAGE_COPY_SPARE_BYTES`` -> PASS, else
    WARN. NEVER FAIL: a too-full disk only degrades Vaultime to running
    from its mount with worse quit guarantees (design decision,
    2026-12-17) — warn, don't block. No exit code is predicted; UNKNOWN
    when the AppImage size is unknown (Piece 4: launch.json missing or
    path not executable -> ``appimage_path=None``).

Warn-vs-fail semantics (``CheckState``):

- FAIL     — Vaultime would refuse the start with the predicted exit
             code; ``Preflight.ok`` is False and the panel blocks start.
- WARN     — the start may still work, just degraded (disk only): it
             NEVER blocks.
- UNKNOWN  — the check could not be made: it NEVER blocks.
- PASS     — all good.

``Preflight.ok`` = no FAIL among the results; WARN and UNKNOWN never
block. Exit 13 (another Vaultime already counting) and 15 (another still
quitting) are runtime states, not preflight-checkable — Piece 6/7 handles
them.

Hard rules this module lives by:

- It NEVER starts or stops anything, and never touches files beyond
  READING them: no create, no delete, no chmod. The only sockets touched
  are connect-and-close probes.
- It NEVER reads or fixes Vaultime's own config (settings, keyring,
  backups, sync) — out of scope, no sanctioned surface.
- It NEVER does game detection; Vaultime's process detection is the
  single source of truth.

How Piece 6 consumes a ``Preflight``:

- ``preflight.ok`` gates the start (False -> do not run systemd-run).
- ``preflight.display`` feeds ``--setenv=DISPLAY=...``.
- The per-check ``CheckResult``s (state, predicted_exit, detail,
  free_hint) are what the journal line and the QAM panel render.

Every environment input is a keyword parameter of ``run_preflight``
(home, xdg_runtime_dir, uid, appimage_path, the dbus address, the
disk_usage callable) so the suite is testable on a Linux dev machine —
no Deck, no Vaultime, no network.
"""

import dataclasses
import enum
import fnmatch
import logging
import os
import re
import shutil
import socket

__all__ = [
    "APPIMAGE_COPY_SPARE_BYTES",
    "BUS_CONNECT_TIMEOUT_S",
    "BUS_FILENAME",
    "CheckName",
    "CheckResult",
    "CheckState",
    "DATA_FOLDER_RELPATH",
    "GAMESCOPE_ENV_FILENAME",
    "parse_env_file",
    "Preflight",
    "run_preflight",
]

# Spare bytes required on the data-folder filesystem ON TOP of the
# AppImage size: Vaultime copies the AppImage before running it
# (appimage/mod.rs make_copy, verified 2026-12-17 — the old ~300 MB
# figure was WRONG).
APPIMAGE_COPY_SPARE_BYTES = 500_000_000

# Vaultime's data folder, relative to the player's home (deck on Deck).
DATA_FOLDER_RELPATH = os.path.join(".local", "share", "com.vaultime.app")

# Database-looking file names inside the data folder. Vaultime does NOT
# contractually name its database file; preflight guesses by extension
# and never opens anything (a db that exists but does not open is exit
# 11 — explicitly uncheckable preflight).
_DB_GLOBS = ("*.db", "*.sqlite", "*.sqlite3")

# gamescope writes the Game Mode display environment here (under
# $XDG_RUNTIME_DIR); plain KEY=VALUE lines.
GAMESCOPE_ENV_FILENAME = "gamescope-environment"

# The session bus default location under the runtime dir.
BUS_FILENAME = "bus"

# How long the bus probe waits for a connect (seconds).
BUS_CONNECT_TIMEOUT_S = 1.0


class CheckName(enum.Enum):
    """The preflight checks, in report order."""

    DATA_FOLDER = "data_folder"
    SESSION_BUS = "session_bus"
    GAMESCOPE_DISPLAY = "gamescope_display"
    DISK = "disk"


class CheckState(enum.Enum):
    """How one check ended. Only FAIL blocks (see the module docstring)."""

    PASS = "pass"
    FAIL = "fail"
    WARN = "warn"
    UNKNOWN = "unknown"


@dataclasses.dataclass(frozen=True)
class CheckResult:
    """One check's verdict.

    - ``predicted_exit`` — the Vaultime exit code this check PREDICTS when
      the state is FAIL (None otherwise: PASS/WARN/UNKNOWN never predict a
      refusal, and DISK predicts no exit code at all).
    - ``detail`` — short human-readable reason for the journal/panel.
    - ``display`` — the DISPLAY value surfaced by GAMESCOPE_DISPLAY (None
      for every other check), for ``--setenv=DISPLAY=...``.
    - ``free_hint`` — optional numbers for the panel (DISK): ``bytes_free``
      and ``bytes_needed``, either may be None when unknown.
    """

    name: CheckName
    state: CheckState
    predicted_exit: int | None
    detail: str
    display: str | None = None
    free_hint: dict | None = None


@dataclasses.dataclass(frozen=True)
class Preflight:
    """The whole suite's verdict.

    - ``results`` — one ``CheckResult`` per check, in ``CheckName`` order.
      Every check always reports: one FAIL never stops the others.
    - ``ok`` — no FAIL among the results; WARN and UNKNOWN never block.
    """

    results: list[CheckResult]
    ok: bool

    @property
    def display(self) -> str | None:
        """The DISPLAY value from GAMESCOPE_DISPLAY (None when that check
        did not surface one) — Piece 6 feeds this to
        ``--setenv=DISPLAY=...``."""
        result = self.get(CheckName.GAMESCOPE_DISPLAY)
        return result.display if result is not None else None

    def get(self, name: CheckName) -> CheckResult | None:
        """The result for one check, or None if absent."""
        for result in self.results:
            if result.name is name:
                return result
        return None


# ------------------------------------------------------------- helpers ---


def _bus_path_from_address(address: str) -> str | None:
    """The path of a ``unix:path=...`` D-Bus address, or None when the
    address is not that form. Addresses look like
    ``unix:path=/run/user/1000/bus;guid=...`` — anything that is not the
    ``unix:path=`` transport (e.g. a tcp address) is None, and the caller
    falls back to the runtime-dir default bus."""
    for part in address.split(";"):
        if part.startswith("unix:path="):
            path = part[len("unix:path=") :]
            return path or None
    return None


def _probe_unix_socket(path: str, timeout_s: float) -> None:
    """Connect a FRESH AF_UNIX/SOCK_STREAM socket to ``path`` and close it
    again WITHOUT sending anything (D-Bus is never spoken). Raises
    OSError (incl. timeout) / ValueError when the socket is not
    connectable. Read-only by construction: a connect-and-close changes
    no state on either side."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout_s)
        sock.connect(path)
    finally:
        sock.close()


def parse_env_file(text: str) -> dict[str, str]:
    """Parse a plain KEY=VALUE environment file (gamescope's format):
    tolerate other keys, ignore comments (``#``) and blank lines; the
    first value of a key wins."""
    env: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep:
            continue  # not a KEY=VALUE line: ignore
        key = key.strip()
        if key and key not in env:
            env[key] = value.strip()
    return env


# -------------------------------------------------------------- checks ---


def _check_data_folder(home: str) -> CheckResult:
    """PASS when ``<home>/.local/share/com.vaultime.app`` exists and holds
    a database-looking file, else FAIL predicts exit 10 ("Vaultime never
    ran in Desktop Mode"). Vaultime does not contractually name its
    database file, so the extension guess (*.db / *.sqlite / *.sqlite3,
    top level) is all preflight has. A db that exists but does not open
    is exit 11 — explicitly uncheckable here."""
    data_dir = os.path.join(home, DATA_FOLDER_RELPATH)
    if not os.path.isdir(data_dir):
        return CheckResult(
            CheckName.DATA_FOLDER,
            CheckState.FAIL,
            10,
            f"data folder {data_dir} does not exist — Vaultime never ran in Desktop Mode",
        )
    try:
        names = os.listdir(data_dir)
    except OSError as exc:
        return CheckResult(
            CheckName.DATA_FOLDER,
            CheckState.FAIL,
            10,
            f"data folder {data_dir} exists but cannot be listed: {exc}",
        )
    for name in names:
        if any(fnmatch.fnmatch(name, pattern) for pattern in _DB_GLOBS):
            return CheckResult(
                CheckName.DATA_FOLDER,
                CheckState.PASS,
                None,
                f"data folder {data_dir} holds a database ({name})",
            )
    return CheckResult(
        CheckName.DATA_FOLDER,
        CheckState.FAIL,
        10,
        f"data folder {data_dir} exists but holds no database-looking file "
        f"({' '.join(_DB_GLOBS)}) — Vaultime never ran in Desktop Mode",
    )


def _check_session_bus(xdg_runtime_dir: str, dbus_address: str | None) -> CheckResult:
    """PASS when the session bus socket is connectable, else FAIL predicts
    exit 12 ("no session bus"). The address is ``DBUS_SESSION_BUS_ADDRESS``
    when given in ``unix:path=...`` form, else the runtime-dir default
    ``<xdg_runtime_dir>/bus``. The probe connects and closes — D-Bus is
    never spoken."""
    parsed = _bus_path_from_address(dbus_address) if dbus_address else None
    if parsed is not None:
        path = parsed
    else:
        path = os.path.join(xdg_runtime_dir, BUS_FILENAME)
    if not path:
        return CheckResult(
            CheckName.SESSION_BUS,
            CheckState.FAIL,
            12,
            "no session bus path to probe",
        )
    try:
        _probe_unix_socket(path, BUS_CONNECT_TIMEOUT_S)
    except (OSError, ValueError) as exc:
        return CheckResult(
            CheckName.SESSION_BUS,
            CheckState.FAIL,
            12,
            f"session bus {path} is not connectable: {exc}",
        )
    return CheckResult(
        CheckName.SESSION_BUS,
        CheckState.PASS,
        None,
        f"session bus {path} is connectable",
    )


def _check_gamescope_display(xdg_runtime_dir: str) -> CheckResult:
    """PASS when ``$XDG_RUNTIME_DIR/gamescope-environment`` carries a
    DISPLAY, else FAIL predicts exit 14. The presence of the file IS the
    gamescope signal from outside; the value is passed through for
    ``--setenv=DISPLAY=...`` and not judged — Vaultime itself refuses a
    wrong display with 14."""
    path = os.path.join(xdg_runtime_dir, GAMESCOPE_ENV_FILENAME)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        return CheckResult(
            CheckName.GAMESCOPE_DISPLAY,
            CheckState.FAIL,
            14,
            f"gamescope environment file {path} cannot be read: {exc}",
        )
    display = parse_env_file(text).get("DISPLAY")
    if not display:
        return CheckResult(
            CheckName.GAMESCOPE_DISPLAY,
            CheckState.FAIL,
            14,
            f"{path} carries no DISPLAY — gamescope's first Xwayland display is unknown",
        )
    if not re.fullmatch(r":\d+(?:\.\d+)?", display):
        # The value is passed verbatim via --setenv; only accept the
        # X display shape (:0, :0.0, :1) so a tampered env file cannot
        # smuggle option-like or control characters into the child.
        return CheckResult(
            CheckName.GAMESCOPE_DISPLAY,
            CheckState.FAIL,
            14,
            f"{path} carries a malformed DISPLAY {display!r} — expected :<n>[.<n>]",
        )
    return CheckResult(
        CheckName.GAMESCOPE_DISPLAY,
        CheckState.PASS,
        None,
        f"gamescope display {display} from {path} — passed through, "
        "Vaultime refuses a wrong display with 14",
        display=display,
    )


def _check_disk(
    anchor: str,
    appimage_path: str | None,
    disk_usage,
) -> CheckResult:
    """PASS/WARN/UNKNOWN on free space of the DATA FOLDER filesystem:

    - needed = AppImage size + ``APPIMAGE_COPY_SPARE_BYTES`` (None when
      the size is unknown — ``appimage_path`` None or not stat-able);
    - free < needed -> WARN, NEVER FAIL: a too-full disk only degrades
      Vaultime to running from its mount with worse quit guarantees
      (design decision, 2026-12-17) — warn, don't block;
    - unknown AppImage size -> UNKNOWN with ``bytes_needed=None``.

    No exit code is predicted (a full disk is not in the exit table).
    """
    needed: int | None = None
    size_note: str | None = None
    if appimage_path is None:
        size_note = (
            "AppImage size unknown (launch.json does not name an executable AppImage)"
        )
    else:
        try:
            needed = os.path.getsize(appimage_path) + APPIMAGE_COPY_SPARE_BYTES
        except OSError as exc:
            size_note = f"AppImage size unknown ({appimage_path}: {exc})"

    try:
        free = int(disk_usage(anchor).free)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        return CheckResult(
            CheckName.DISK,
            CheckState.UNKNOWN,
            None,
            f"free space on the data-folder filesystem ({anchor}) could not be determined: {exc}",
        )

    hint = {"bytes_free": free, "bytes_needed": needed}
    if needed is None:
        return CheckResult(
            CheckName.DISK,
            CheckState.UNKNOWN,
            None,
            f"{size_note}; {free} bytes free on the data-folder filesystem",
            free_hint=hint,
        )
    if free < needed:
        return CheckResult(
            CheckName.DISK,
            CheckState.WARN,
            None,
            f"only {free} bytes free on the data-folder filesystem, {needed} needed "
            f"(AppImage size + {APPIMAGE_COPY_SPARE_BYTES} spare) — Vaultime would "
            "run from its mount with worse quit guarantees",
            free_hint=hint,
        )
    return CheckResult(
        CheckName.DISK,
        CheckState.PASS,
        None,
        f"{free} bytes free on the data-folder filesystem, {needed} needed",
        free_hint=hint,
    )


# -------------------------------------------------------------- suite ---


def _log_result(logger: logging.Logger | None, result: CheckResult) -> None:
    """Log every non-PASS result (PASS stays at debug), then pass it
    through — same shape as status_client's outcome logging."""
    if logger is None:
        return
    if result.state is CheckState.PASS:
        logger.debug("vaultime preflight %s: pass — %s", result.name.value, result.detail)
    else:
        logger.warning(
            "vaultime preflight %s: %s — %s", result.name.value, result.state.value, result.detail
        )


def run_preflight(
    *,
    home: str,
    xdg_runtime_dir: str | None = None,
    uid: int | None = None,
    appimage_path: str | None = None,
    dbus_session_bus_address: str | None = None,
    logger: logging.Logger | None = None,
    disk_usage=None,
) -> Preflight:
    """Run all four checks and return the ``Preflight``.

    Keyword-only environment inputs (every one injectable for testing):

    - ``home`` — the player's home (deck on Deck); the data folder is
      ``<home>/.local/share/com.vaultime.app``.
    - ``xdg_runtime_dir`` — None/empty derives ``/run/user/<uid>`` (Decky
      hands the backend no XDG_RUNTIME_DIR).
    - ``uid`` — the player's uid (1000 on Deck); used for the runtime-dir
      derivation and as log context.
    - ``appimage_path`` — the executable AppImage Piece 4 resolved from
      launch.json; None (missing / not executable) makes DISK UNKNOWN.
    - ``dbus_session_bus_address`` — None reads ``DBUS_SESSION_BUS_ADDRESS``
      from the environment; only the ``unix:path=...`` form is understood.
    - ``logger`` — optional ``logging.Logger`` (injected, no decky import).
    - ``disk_usage`` — callable used on the data-folder filesystem anchor;
      defaults to ``shutil.disk_usage`` (os.statvfs underneath).

    Every check always reports, in ``CheckName`` order: one FAIL never
    stops the others, and even an unexpected error inside a check becomes
    an UNKNOWN result — the suite never raises. ``ok`` = no FAIL; WARN
    and UNKNOWN never block.
    """
    if not xdg_runtime_dir:
        if uid is None:
            uid = os.getuid()
        xdg_runtime_dir = f"/run/user/{uid}"
    if dbus_session_bus_address is None:
        dbus_session_bus_address = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    if disk_usage is None:
        disk_usage = shutil.disk_usage

    data_dir = os.path.join(home, DATA_FOLDER_RELPATH)
    # The disk check measures the DATA FOLDER filesystem — never the
    # AppImage's, never /tmp. When the data folder does not exist yet
    # (DATA_FOLDER already FAILs then), home is the closest existing
    # anchor on the same filesystem.
    anchor = data_dir if os.path.isdir(data_dir) else home

    checks = (
        (CheckName.DATA_FOLDER, lambda: _check_data_folder(home)),
        (CheckName.SESSION_BUS, lambda: _check_session_bus(xdg_runtime_dir, dbus_session_bus_address)),
        (CheckName.GAMESCOPE_DISPLAY, lambda: _check_gamescope_display(xdg_runtime_dir)),
        (CheckName.DISK, lambda: _check_disk(anchor, appimage_path, disk_usage)),
    )
    results: list[CheckResult] = []
    for name, check in checks:
        try:
            result = check()
        except Exception as exc:  # noqa: BLE001 — a broken check must not
            # take the suite (or the backend) down: report UNKNOWN, keep
            # the other checks reporting. KeyboardInterrupt/SystemExit
            # (BaseException) still propagate.
            if logger is not None:
                logger.exception("vaultime preflight %s raised", name.value)
            result = CheckResult(name, CheckState.UNKNOWN, None, f"check errored: {exc}")
        results.append(result)
        _log_result(logger, result)

    ok = not any(result.state is CheckState.FAIL for result in results)
    if logger is not None:
        logger.debug("vaultime preflight done (uid=%s): ok=%s", uid, ok)
    return Preflight(results=results, ok=ok)