"""decky-vaultime — Decky Loader Python backend (Piece 8: the glue).

The plugin drives Vaultime's own headless Game Mode tracker and shows what
it counts in the QAM. This module is THIN GLUE ONLY: state_hub.py wires
the long-lived pieces (status poller, launch.json watcher, supervisor)
into ONE snapshot + change events; here the hub is built and its
lifecycle runs (orphan handling first), and the vaultime_* surface is
exposed to the loader. ALL logic lives in the decky-free modules.
The module puts its own directory on sys.path before importing its
siblings: the Decky loader execs this file via importlib without the
plugin dir on sys.path (verified live: Decky Loader 3.3.1, Deck,
2026-12-17).

Decky surface — LIVE-VERIFIED (Decky Loader 3.3.1, Deck, 2026-12-17):
the callables ARE the public Plugin methods below (the loader exposes
the Plugin class's public methods as the frontend-callable routes —
method name == route name; there is NO imperative registration API),
and events go out via `decky.emit(...)` — an ASYNC function whose
returned coroutine must be scheduled on the running loop (see
_hub_emit). The `decky` module only exists inside PluginLoader, so the
import below is GUARDED: this file stays import-safe anywhere (the dev
tests import it).
"""

import asyncio
import inspect
import logging
import os
import sys

# Decky's frozen loader (PyInstaller: decky_loader/plugin/sandboxed_plugin.py)
# execs main.py via importlib WITHOUT the plugin dir on sys.path — verified
# live on Decky Loader 3.3.1 / Deck, 2026-12-17. Add it explicitly so the
# sibling-module imports below resolve under the loader too.
_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

try:
    import decky
except ImportError:
    # The `decky` module only exists inside PluginLoader: this file must
    # stay import-safe anywhere (the dev tests import it).
    decky = None

from autostart import GameModeSessionProbe  # noqa: E402
from launchpin import PinStore  # noqa: E402
from plugin_state import PluginStateStore  # noqa: E402
from state_hub import (  # noqa: E402 — import order intentional (see above)
    CALLABLE_ACK_NOTIFICATION,
    CALLABLE_CONFIRM_LAUNCH_PIN,
    CALLABLE_GET_NOTIFICATIONS,
    CALLABLE_GET_STATE,
    CALLABLE_SET_AUTOSTART,
    CALLABLE_START,
    CALLABLE_STOP,
    StateHub,
)

# Fallback logger for import-safe/headless runs (decky is None there).
_LOG = logging.getLogger("decky-vaultime")


def _log(level: str, msg: str, *args) -> None:
    """One log line: through decky.logger inside PluginLoader (the same
    surface the scaffold used), through a stdlib logger otherwise."""
    target = decky.logger if decky is not None else _LOG
    getattr(target, level)(msg, *args)


def _plugin_directory(name: str) -> str | None:
    """Resolve Decky's per-plugin directories without requiring decky in tests."""
    value = getattr(decky, name, None) if decky is not None else None
    return value or os.environ.get(name)


# ------------------------------------- Decky surface (live-verified) ----
#
# LIVE-VERIFIED (Decky Loader 3.3.1, Deck, 2026-12-17):
# - Callables: the loader exposes the Plugin class's PUBLIC METHODS as
#   the frontend-callable routes — the rpc from @decky/api call('<route>')
#   resolves route name == method name. There is NO imperative
#   registration surface (neither register_callable nor registerCallback
#   exists), so the namespaced vaultime_* callables ARE public methods on
#   Plugin below.
# - Events: `decky.emit(...)` EXISTS but is an ASYNC function: calling it
#   returns a coroutine that must be scheduled on the running loop, else
#   events silently never go out (the live journal proved it:
#   RuntimeWarning: coroutine ... was never awaited). _hub_emit handles
#   that below.
# Other plugins share the loader's global namespace — hence every name is
# namespaced vaultime_*, never bare.
#
# Never-crash protocol: every emitter call is isolated in try/except with
# ONE log line on failure, and the hub keeps running headless — the
# callables/snapshot exist, events are logged and dropped.

# Candidate attributes on `decky` for emitting one event (tried in order;
# the first existing one wins). Verified against Decky Loader 3.3.1 and
# 4.0.0 source (backend/decky_loader/plugin/imports/decky.py): only an
# async `emit` exists — no emit_event/send_event. Kept last as harmless
# fallbacks for a future loader; `emit` first so a future same-named
# differently-shaped candidate can never shadow the verified one.
_EMIT_CANDIDATES = ("emit", "emit_event", "send_event")


def _first_attr(names):
    """The first existing attribute of the guarded `decky` module among
    ``names``, or None. A missing surface degrades to a warning +
    headless hub, never a crash."""
    if decky is None:
        return None
    for name in names:
        attr = getattr(decky, name, None)
        if attr is not None:
            return attr
    return None


def _hub_emit(event_name: str, payload: dict) -> None:
    """emit(event_name, payload) for the hub: deliver via the decky event
    emitter when the guarded surface offers one; otherwise log and drop
    (the hub keeps running — callables/get_state still answer).

    LIVE-VERIFIED (Decky 3.3.1): the emitter is an ASYNC function —
    calling it returns a coroutine. _hub_emit runs inside the loader's
    asyncio loop (the hub's callbacks run there — that is where the
    live never-awaited warning proved it runs), so the coroutine is
    scheduled on the running loop and awaited by the loop. No running
    loop, or scheduling refused: ONE log line and drop — close the
    coroutine first so it cannot raise the never-awaited warning
    (the established never-crash protocol)."""
    emitter = _first_attr(_EMIT_CANDIDATES)
    if emitter is None:
        _log("debug", "decky-vaultime: no event emitter; dropping %s", event_name)
        return
    try:
        result = emitter(event_name, payload)
    except Exception as exc:  # noqa: BLE001 — a broken emitter must not
        # kill the hub's loops or the callables (the hub guards its own
        # callbacks too — this is defence in depth).
        _log("warning", "decky-vaultime: emitting %s failed: %s", event_name, exc)
        return
    if not inspect.iscoroutine(result):
        return  # a sync emitter already delivered the event
    try:
        asyncio.get_running_loop().create_task(result)
    except RuntimeError:
        # No running loop (or the loop is closed): the event cannot be
        # delivered — one line and drop.
        result.close()
        _log("warning", "decky-vaultime: no running loop; dropping %s", event_name)


class Plugin:
    """Decky Loader calls the `_`-prefixed hooks below on load/unload; they
    delegate to init()/deinit(), this plugin's own lifecycle methods."""

    # The hub, built in init(); deinit tolerates a missing hub (a failed
    # init must not crash the unload path).
    _hub = None

    async def init(self) -> str:
        """Bring the plugin up: build the hub, run orphan handling FIRST,
        start the poller + watcher. The vaultime_* callables need no
        registration — the loader exposes the public methods directly
        (live-verified Decky 3.x)."""
        _log("info", "decky-vaultime: backend starting")
        logger = decky.logger if decky is not None else _LOG
        state_store = PluginStateStore(
            settings_dir=_plugin_directory("DECKY_PLUGIN_SETTINGS_DIR"),
            runtime_dir=_plugin_directory("DECKY_PLUGIN_RUNTIME_DIR"),
            logger=logger,
        )
        hub = StateHub(
            home=os.path.expanduser("~"),  # Decky backends run as the player
            uid=os.getuid(),
            logger=logger,
            emit=_hub_emit,
            state_store=state_store,
            session_probe=GameModeSessionProbe(uid=os.getuid()),
            # Same directory resolution as the state store — re-deriving
            # it here could silently leave the pin unloaded (banner
            # never appears, pin gate disabled).
            launch_pin=PinStore(settings_dir=state_store.settings_dir, logger=logger),
        )
        self._hub = hub
        # Orphan handling FIRST (Piece 7's path): a tracker orphaned by a
        # killed backend is adopted here, never second-started.
        await hub.on_load()
        await hub.start_tasks()
        if _first_attr(_EMIT_CANDIDATES) is None:
            _log(
                "warning",
                "decky-vaultime: no event emitter on `decky`; events are "
                "logged and dropped (callables/get_state still answer)",
            )
        return "Succeeded"

    async def deinit(self) -> None:
        """Bring the plugin down: stop the poller + watcher.

        UNLOAD DECISION: the systemd unit is deliberately NOT stopped
        here — the tracker keeps counting through a Decky restart, and the
        fresh backend ADOPTS it via hub.on_load() (Piece 7's path).
        Stopping it would throw away a healthy counting session."""
        _log("info", "decky-vaultime: backend stopping")
        hub = self._hub
        if hub is not None:
            await hub.stop_tasks()

    # -- the Decky-exposed callables --------------------------------------
    # LIVE-VERIFIED (Decky Loader 3.3.1, Deck, 2026-12-17): the loader
    # exposes the Plugin class's PUBLIC METHODS as the frontend-callable
    # routes — the method name IS the route the frontend calls. The names
    # below are the wire contract (pinned against the state_hub
    # constants at module level). They NEVER raise out: the hub callables
    # never-raise already, and the not-initialised branches cover a
    # failed init.

    async def vaultime_get_state(self) -> dict:
        """Decky-exposed callable `vaultime_get_state` (method name == frontend route)."""
        if self._hub is None:
            return {"detail": "backend not initialised"}
        return await self._hub.call_get_state()

    async def vaultime_start(self) -> dict:
        """Decky-exposed callable `vaultime_start` (method name == frontend route)."""
        if self._hub is None:
            return {
                "outcome": "internal_error",
                "exit_code": None,
                "detail": "backend not initialised",
                "blocked_by": [],
            }
        return await self._hub.call_start()

    async def vaultime_stop(self) -> dict:
        """Decky-exposed callable `vaultime_stop` (method name == frontend route)."""
        if self._hub is None:
            return {
                "outcome": "internal_error",
                "exit_code": None,
                "detail": "backend not initialised",
                "blocked_by": [],
            }
        return await self._hub.call_stop()

    async def vaultime_set_autostart(self, enabled: bool) -> dict:
        """Persist the plugin-owned autostart preference."""
        if self._hub is None:
            return {"ok": False, "detail": "backend not initialised"}
        return await self._hub.call_set_autostart(enabled)

    async def vaultime_get_notifications(self) -> list[dict]:
        """Return pending notifications for a frontend which just connected."""
        if self._hub is None:
            return []
        return await self._hub.call_get_notifications()

    async def vaultime_confirm_launch_pin(self) -> dict:
        """Confirm a changed launch.json binary as the new hash pin."""
        if self._hub is None:
            return {"ok": False, "detail": "backend not initialised"}
        return await self._hub.call_confirm_launch_pin()

    async def vaultime_ack_notification(self, notification_id: str) -> dict:
        """Acknowledge a notification after its toast has been displayed."""
        if self._hub is None:
            return {"ok": False, "detail": "backend not initialised"}
        return await self._hub.call_ack_notification(notification_id)

    async def _main(self):
        # Asyncio-compatible long-running code, run as a task when the plugin
        # loads. This is the hook decky-loader actually calls (it never calls
        # init()/deinit() directly), so it delegates to them.
        await self.init()

    async def _unload(self):
        # Called first during the unload process; delegates to deinit().
        await self.deinit()


# Contract pins: the method names ARE the wire contract — the
# loader exposes them as the frontend routes, so a rename must fail
# loudly at import time, not silently on the Deck. Plain asserts: cheap,
# and the dev suite pins the same names independently.
assert Plugin.vaultime_get_state.__name__ == CALLABLE_GET_STATE
assert Plugin.vaultime_start.__name__ == CALLABLE_START
assert Plugin.vaultime_stop.__name__ == CALLABLE_STOP
assert Plugin.vaultime_set_autostart.__name__ == CALLABLE_SET_AUTOSTART
assert Plugin.vaultime_get_notifications.__name__ == CALLABLE_GET_NOTIFICATIONS
assert Plugin.vaultime_ack_notification.__name__ == CALLABLE_ACK_NOTIFICATION
assert Plugin.vaultime_confirm_launch_pin.__name__ == CALLABLE_CONFIRM_LAUNCH_PIN