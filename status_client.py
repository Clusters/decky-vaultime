#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# SPDX-FileCopyrightText: 2026 Clusters
#
# SHIPS WITH THE PLUGIN — backend status client + poller for Vaultime's
# Game Mode status socket (Piece 3 / Milestone A). Python 3.12, stdlib
# only; deliberately NO 'import decky' (that name only exists inside
# PluginLoader) — an optional logging.Logger is injected by the caller.

"""Status client + poller for Vaultime's Game Mode status socket.

Vaultime 0.9 answers on a Unix socket at
``$XDG_RUNTIME_DIR/vaultime/game-mode.sock``. The whole contract
(https://vaultime.org/docs/game-mode-plugins/), as far as this module is
concerned:

- Send ONE JSON line, ``{"v": 1, "ask": "status"}`` + ``\\n`` (the JSON is
  25 bytes, 26 on the wire with the newline — inside the 35-byte limit),
  then read ONE line back. Nothing else is ever sent.
- The answer is ``{"v":1,"status":{...}}``; ``status`` is null for a
  request of another version or an unknown ask — for OUR v=1 status
  request that is an anomaly (PROTOCOL_NULL), never the normal case.
- A connection that sends more than 35 bytes, sends no complete line
  within 2 s, or sends garbage is closed without an answer.
- While Vaultime's database is busy the socket answers nothing at all:
  the client must just retry later.

Hard rules this module lives by:

- It NEVER writes or signs sessions; Vaultime signs every session with
  the device key and this module stays outside that trust model.
- It NEVER detects games; Vaultime's process-based detection is the
  single source of truth.
- It only ever READS this socket: "status" is the only ask, and nothing
  sent here can change state.

Outcome classification (``StatusOutcome``):

- ``OK``            — status dict parsed + validated into ``VaultimeStatus``
- ``PROTOCOL_NULL`` — well-formed answer with ``status`` null (anomaly)
- ``NO_ANSWER``     — peer closed with no bytes / partial line / empty
- ``TIMEOUT``       — no complete answer line within ``timeout_s``
- ``CONNECT_ERROR`` — socket missing / refused / permission; Vaultime
                      simply isn't running (distinct from NO_ANSWER)
- ``BAD_DATA``      — non-JSON, wrong shape, wrong types; flagged, never
                      raised, detail kept short (at most ~120 bytes of the
                      raw answer for diagnosis)

``request_status`` never raises for these — it always returns a
``StatusResult``.
"""

import asyncio
import dataclasses
import enum
import json
import logging
import os

__all__ = [
    "GameStatus",
    "VaultimeStatus",
    "StatusOutcome",
    "StatusResult",
    "REQUEST_LINE",
    "default_socket_path",
    "request_status",
    "StatusPoller",
]

# The one and only request this module ever sends: json.dumps of
# {"v": 1, "ask": "status"} is 25 bytes; + b"\n" is 26 on the wire,
# inside the 35-byte line limit. Nothing else, ever.
REQUEST_LINE = json.dumps({"v": 1, "ask": "status"}).encode() + b"\n"

# Default cadence/timing for the poll loop.
DEFAULT_INTERVAL_S = 2.5
DEFAULT_TIMEOUT_S = 5.0

# How much of a bad raw answer goes into a StatusResult detail.
_RAW_PREVIEW_LIMIT = 120

# Cap on one answer line from the status socket. The status payload is
# small (a handful of running games with title + elapsed) — the largest
# fixture is ~260 bytes — so 64 KiB is ~250x headroom. Raise this only
# if the protocol ever gains bulky fields (e.g. cover images); an
# over-limit line fails closed as BAD_DATA, never parsed truncated.
MAX_RESPONSE_LINE_BYTES = 65536


@dataclasses.dataclass(frozen=True)
class GameStatus:
    """One running game, as Vaultime reports it. ``title`` is None when the
    game is hidden from the tracker."""

    title: str | None
    runtime_ms: int
    active_ms: int
    idle_ms: int


@dataclasses.dataclass(frozen=True)
class VaultimeStatus:
    """The whole ``status`` object of a well-formed answer."""

    version: str
    running: list[GameStatus]
    played_today_ms: int
    played_recent_ms: int
    recent_days: int
    key_waits: bool


class StatusOutcome(enum.Enum):
    """How one status request ended."""

    OK = "ok"
    PROTOCOL_NULL = "protocol_null"
    NO_ANSWER = "no_answer"
    TIMEOUT = "timeout"
    CONNECT_ERROR = "connect_error"
    BAD_DATA = "bad_data"


@dataclasses.dataclass(frozen=True)
class StatusResult:
    """One request's classification: the outcome plus — when there is one —
    the parsed model and a short diagnostic detail."""

    outcome: StatusOutcome
    status: VaultimeStatus | None = None
    detail: str | None = None

    @property
    def good(self) -> bool:
        """True only for a fully parsed, validated status."""
        return self.outcome is StatusOutcome.OK


def default_socket_path() -> str:
    """``$XDG_RUNTIME_DIR/vaultime/game-mode.sock``, falling back to
    ``/run/user/<uid>/vaultime/game-mode.sock`` when the env var is unset
    (Decky backends get no XDG_RUNTIME_DIR). Callers can always pass an
    explicit path instead."""
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime_dir:
        runtime_dir = f"/run/user/{os.getuid()}"
    return os.path.join(runtime_dir, "vaultime", "game-mode.sock")


# ------------------------------------------------------------- parsing ---


class _BadData(Exception):
    """Internal: a strict-validation failure with a short message."""


def _raw_preview(line: bytes) -> str:
    """At most ~120 bytes of the raw answer, for diagnosis only."""
    head = line[:_RAW_PREVIEW_LIMIT]
    text = head.decode("utf-8", errors="replace")
    if len(line) > _RAW_PREVIEW_LIMIT:
        text += "…"
    return text


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise _BadData(message)


def _require_int(obj: dict, key: str, where: str) -> int:
    _require(key in obj, f"{where}{key}: missing")
    value = obj[key]
    # bool is an int subclass; a JSON true/false is NOT a number here.
    _require(
        isinstance(value, int) and not isinstance(value, bool),
        f"{where}{key}: expected int, got {type(value).__name__}",
    )
    return value


def _require_str(obj: dict, key: str, where: str) -> str:
    _require(key in obj, f"{where}{key}: missing")
    value = obj[key]
    _require(isinstance(value, str), f"{where}{key}: expected str, got {type(value).__name__}")
    return value


def _parse_game(obj: object, index: int) -> GameStatus:
    where = f"running[{index}]."
    _require(isinstance(obj, dict), f"{where}expected object, got {type(obj).__name__}")
    title = obj.get("title")
    _require(
        title is None or isinstance(title, str),
        f"{where}title: expected str or null, got {type(title).__name__}",
    )
    return GameStatus(
        title=title,
        runtime_ms=_require_int(obj, "runtime_ms", where),
        active_ms=_require_int(obj, "active_ms", where),
        idle_ms=_require_int(obj, "idle_ms", where),
    )


def _parse_status(status: object) -> VaultimeStatus:
    """Strict validation of the status object. Unknown EXTRA keys are
    tolerated (the contract may grow); wrong types / missing keys are not."""
    _require(isinstance(status, dict), f"status: expected object, got {type(status).__name__}")
    running_raw = status.get("running")
    _require(
        isinstance(running_raw, list),
        f"running: expected list, got {type(running_raw).__name__}",
    )
    _require("key_waits" in status, "key_waits: missing")
    key_waits = status["key_waits"]
    _require(
        isinstance(key_waits, bool),
        f"key_waits: expected bool, got {type(key_waits).__name__}",
    )
    return VaultimeStatus(
        version=_require_str(status, "version", ""),
        running=[_parse_game(game, i) for i, game in enumerate(running_raw)],
        played_today_ms=_require_int(status, "played_today_ms", ""),
        played_recent_ms=_require_int(status, "played_recent_ms", ""),
        recent_days=_require_int(status, "recent_days", ""),
        key_waits=key_waits,
    )


def _result_from_line(line: bytes) -> StatusResult:
    """Classify one complete answer line (``\\n``-terminated)."""
    try:
        answer = json.loads(line)
    except ValueError:
        return StatusResult(
            StatusOutcome.BAD_DATA,
            detail=f"answer is not JSON: {_raw_preview(line)!r}",
        )
    if not isinstance(answer, dict):
        return StatusResult(
            StatusOutcome.BAD_DATA,
            detail=f"answer is not an object: {_raw_preview(line)!r}",
        )
    if "status" not in answer:
        return StatusResult(
            StatusOutcome.BAD_DATA,
            detail=f"answer has no \"status\" key: {_raw_preview(line)!r}",
        )
    status = answer["status"]
    if status is None:
        # A v=1 "status" ask always gets a status object; null means the
        # answer was meant for another version/ask. Anomaly, flagged.
        return StatusResult(
            StatusOutcome.PROTOCOL_NULL,
            detail="well-formed answer with status=null (anomaly for a v=1 status ask)",
        )
    try:
        model = _parse_status(status)
    except _BadData as exc:
        return StatusResult(StatusOutcome.BAD_DATA, detail=str(exc))
    return StatusResult(StatusOutcome.OK, status=model)


# ------------------------------------------------------------- client ---


async def request_status(
    sock_path: str,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    logger: logging.Logger | None = None,
) -> StatusResult:
    """One status request on a FRESH connection: send exactly REQUEST_LINE,
    read one line, classify. Never raises for protocol-level outcomes —
    always returns a ``StatusResult``.

    Outcomes: OK / PROTOCOL_NULL / NO_ANSWER / TIMEOUT / CONNECT_ERROR /
    BAD_DATA (see the module docstring). ``logger`` (an optional
    ``logging.Logger``) gets a line for every non-OK outcome.
    """
    try:
        reader, writer = await asyncio.open_unix_connection(path=sock_path)
    except (OSError, ValueError) as exc:
        # Socket missing / refused / permission / not a socket: Vaultime
        # simply isn't running. Distinct from NO_ANSWER.
        return _logged(
            logger,
            StatusResult(StatusOutcome.CONNECT_ERROR, detail=f"connect failed: {exc}"),
            "debug",
        )

    try:
        writer.write(REQUEST_LINE)
        await writer.drain()
    except (OSError, ValueError) as exc:
        # The peer went away around the write: no answer came back.
        return _logged(
            logger,
            StatusResult(StatusOutcome.NO_ANSWER, detail=f"send failed: {exc}"),
            "debug",
        )

    try:
        # Chunked read with an explicit cap: StreamReader.readuntil()
        # has no limit parameter on Python 3.12 (SteamOS), so enforce
        # the cap here. An unbounded line from a same-user peer must
        # not grow memory: fail closed, never parse a truncated prefix.
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = await asyncio.wait_for(reader.read(1024), timeout=timeout_s)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_RESPONSE_LINE_BYTES:
                return _logged(
                    logger,
                    StatusResult(
                        StatusOutcome.BAD_DATA,
                        detail=f"answer line exceeded {MAX_RESPONSE_LINE_BYTES} bytes",
                    ),
                    "warning",
                )
            chunks.append(chunk)
            if chunk.endswith(b"\n"):
                break
        line = b"".join(chunks)
    except asyncio.TimeoutError:
        return _logged(
            logger,
            StatusResult(StatusOutcome.TIMEOUT, detail=f"no complete answer line within {timeout_s:g} s"),
            "debug",
        )
    except (OSError, ValueError) as exc:
        return _logged(
            logger,
            StatusResult(StatusOutcome.NO_ANSWER, detail=f"read failed: {exc}"),
            "debug",
        )
    finally:
        # Whatever happened, this connection is done: never leave it
        # half-open.
        try:
            writer.close()
        except OSError:
            pass

    if not line:
        # Peer closed with no bytes at all.
        return _logged(
            logger,
            StatusResult(StatusOutcome.NO_ANSWER, detail="peer closed without answering"),
            "debug",
        )
    if not line.endswith(b"\n"):
        # Partial line at EOF: the peer closed mid-answer.
        return _logged(
            logger,
            StatusResult(StatusOutcome.NO_ANSWER, detail=f"partial answer line: {_raw_preview(line)!r}"),
            "debug",
        )

    return _logged(logger, _result_from_line(line[:-1]), "warning")


def _logged(
    logger: logging.Logger | None,
    result: StatusResult,
    level: str,
) -> StatusResult:
    """Log every non-OK outcome (OK stays silent), then pass it through."""
    if logger is not None and result.outcome is not StatusOutcome.OK:
        getattr(logger, level)(
            "vaultime status %s: %s", result.outcome.value, result.detail or ""
        )
    return result


# ------------------------------------------------------------- poller ---


class StatusPoller:
    """Polls the status socket on an interval and keeps the latest good
    ``VaultimeStatus``.

    By construction there is exactly ONE connection outstanding at any
    time: each tick runs one ``request_status`` to completion (or
    cancellation) before the next. ``request_status`` never raises for
    protocol-level outcomes, so the loop only ever ends via ``stop()`` or
    task cancellation.

    Surface (what Piece 8 wires into Decky callables/events):

    - ``StatusPoller(sock_path=None, *, interval_s=2.5, timeout_s=5.0,
      logger=None, on_update=None, on_outcome=None)`` — ``sock_path``
      None means ``default_socket_path()``; ``on_update(model)`` fires on
      every OK with the new ``VaultimeStatus``; ``on_outcome(result)``
      fires on every tick with the full ``StatusResult``.
    - ``await start()`` / ``await stop()`` — stop cancels promptly and
      waits for the in-flight request to close its connection; calling
      stop() on a stopped poller is a no-op.
    - ``last_status`` (``VaultimeStatus | None``, the last good model —
      it survives failure streaks), ``last_result`` (the ``StatusResult``
      of the most recent tick), ``consecutive_failures`` (int, reset on
      every OK), ``running`` (bool).
    """

    def __init__(
        self,
        sock_path: str | None = None,
        *,
        interval_s: float = DEFAULT_INTERVAL_S,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        logger: logging.Logger | None = None,
        on_update=None,
        on_outcome=None,
    ) -> None:
        self._sock_path = sock_path if sock_path is not None else default_socket_path()
        self._interval_s = interval_s
        self._timeout_s = timeout_s
        self._logger = logger
        self._on_update = on_update
        self._on_outcome = on_outcome
        self._task: asyncio.Task | None = None
        self._last_status: VaultimeStatus | None = None
        self._last_result: StatusResult | None = None
        self._consecutive_failures = 0

    # -- state ----------------------------------------------------------

    @property
    def sock_path(self) -> str:
        return self._sock_path

    @property
    def interval_s(self) -> float:
        return self._interval_s

    @property
    def timeout_s(self) -> float:
        return self._timeout_s

    @property
    def last_status(self) -> VaultimeStatus | None:
        """The last good model; survives failure streaks."""
        return self._last_status

    @property
    def last_result(self) -> StatusResult | None:
        """The StatusResult of the most recent tick, or None before the
        first tick finished."""
        return self._last_result

    @property
    def consecutive_failures(self) -> int:
        """Consecutive non-OK outcomes; reset on every OK."""
        return self._consecutive_failures

    @property
    def running(self) -> bool:
        """True while the poll task is alive."""
        return self._task is not None and not self._task.done()

    # -- lifecycle --------------------------------------------------------

    async def start(self) -> None:
        """Start polling. Idempotent: starting a running poller is a no-op."""
        if self.running:
            return
        self._task = asyncio.create_task(self._run(), name="vaultime-status-poller")

    async def stop(self) -> None:
        """Stop polling. Cancels the poll task and waits for it, so an
        in-flight request closes its connection before this returns. No
        orphan task, no half-open connection. Idempotent."""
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
            result = await request_status(
                self._sock_path, timeout_s=self._timeout_s, logger=self._logger
            )
            self._record(result)
            await asyncio.sleep(self._interval_s)

    def _record(self, result: StatusResult) -> None:
        self._last_result = result
        if result.outcome is StatusOutcome.OK:
            self._last_status = result.status
            self._consecutive_failures = 0
        else:
            self._consecutive_failures += 1
        # on_update fires only with a model (i.e. only on OK); on_outcome
        # fires on every tick. A misbehaving callback must not kill the
        # poll loop: log and keep polling.
        if result.status is not None:
            self._notify(self._on_update, result.status)
        self._notify(self._on_outcome, result)

    def _notify(self, callback, arg) -> None:
        if callback is None:
            return
        try:
            callback(arg)
        except Exception:  # noqa: BLE001 — the loop must survive
            if self._logger is not None:
                self._logger.exception("vaultime status: callback %r raised", callback)