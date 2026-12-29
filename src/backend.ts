// The ONE file that talks to the Decky Loader bridge: the thin adapter
// between the React panel and @decky/api, with explicit TS types. If
// anything about the bridge surface differs on a live Deck, Piece 12's
// check touches EXACTLY this file (and nothing else).
//
// Discovered surface — @decky/api 1.2.0 (node_modules/@decky/api/dist/
// index.d.ts, lines 10-13; the runtime re-exports the loader's own api
// object, dist/index.js lines 23-26):
//
//   - call(route, ...args) -> Promise<Return>      plugin->backend RPC
//     (index.d.ts:10). `callable(route)` (index.d.ts:11) also exists —
//     the same RPC pre-bound to a route; `call` is used as the most
//     standard direct helper for plugin-to-backend RPC.
//   - addEventListener(event, listener)            backend->frontend
//     events (index.d.ts:12).
//   - removeEventListener(event, listener) -> void unsubscribe
//     (index.d.ts:13).
//
// There is NO Router-based event API in this package (@decky/ui's
// Router is Steam navigation). addEventListener's RETURN value is
// typed but undocumented ((...args) => any) — cleanup uses the
// documented removeEventListener instead, holding the listener
// reference.
//
// PIECE 12: verify live — the listener-argument shape. The backend
// emits ONE payload dict per event (main.py's emitter calls
// emitter(event_name, payload); state_hub.py builds both payloads), so
// each listener here is typed to receive that single payload. If the
// running loader hands listeners a different argument shape (e.g.
// spread args or an envelope), adjust the two wrappers below — the
// names vaultime_status_changed / vaultime_state_changed and the
// payload types are settled by state_hub.py and are NOT in question.

import { addEventListener, call, removeEventListener, toaster } from "@decky/api";
import type { ToastData } from "@decky/api";

import type {
  StateSnapshot,
  SupervisorCallResult,
  VaultimeNotification,
  VaultimeStatusEvent,
} from "./types";

/** ``vaultime_get_state`` — the whole snapshot (state_hub.py: the RPC
 * never raises; an internal crash returns {"detail": ...}, see
 * StateSnapshot's note in types.ts). */
export function getState(): Promise<StateSnapshot> {
  return call<[], StateSnapshot>("vaultime_get_state");
}

/** ``vaultime_start`` — start the tracker unit (state_hub.call_start;
 * the controls in src/controls.tsx call this — Piece 10). The plain
 * dict it returns is a SupervisorCallResult; the unit's end result and
 * the preflight run ride inside the SNAPSHOT (vaultime_state_changed),
 * not in this return. */
export function callStart(): Promise<SupervisorCallResult> {
  return call<[], SupervisorCallResult>("vaultime_start");
}

/** ``vaultime_stop`` — stop the tracker unit (state_hub.call_stop; the
 * controls in src/controls.tsx call this — Piece 10). Same return
 * contract as callStart. */
export function callStop(): Promise<SupervisorCallResult> {
  return call<[], SupervisorCallResult>("vaultime_stop");
}

/** ``vaultime_confirm_launch_pin`` — the user accepts the current
 * launch.json binary as the new hash pin (after a Vaultime update). */
export function confirmLaunchPin(): Promise<{ ok: boolean; detail?: string }> {
  return call<[], { ok: boolean; detail?: string }>("vaultime_confirm_launch_pin");
}

/** ``vaultime_set_autostart`` — persist the plugin-owned preference. */
export function callSetAutostart(
  enabled: boolean,
): Promise<{ ok: boolean; autostart?: boolean; detail?: string }> {
  return call<[boolean], { ok: boolean; autostart?: boolean; detail?: string }>(
    "vaultime_set_autostart",
    enabled,
  );
}

/** ``vaultime_get_notifications`` — retrieve unacknowledged toast payloads. */
export function getNotifications(): Promise<VaultimeNotification[]> {
  return call<[], VaultimeNotification[]>("vaultime_get_notifications");
}

/** ``vaultime_ack_notification`` — remove a delivered outbox entry. */
export function ackNotification(
  notificationId: string,
): Promise<{ ok: boolean; detail?: string }> {
  return call<[string], { ok: boolean; detail?: string }>(
    "vaultime_ack_notification",
    notificationId,
  );
}

/** Display a Decky/Steam toast through the single frontend API seam. */
export function showToast(toast: ToastData): void {
  toaster.toast(toast);
}

/** Subscribe to ``vaultime_status_changed`` (the status slice only);
 * returns the disposer to call on unmount. */
export function onStatusChanged(
  listener: (event: VaultimeStatusEvent) => void,
): () => void {
  addEventListener<[VaultimeStatusEvent]>("vaultime_status_changed", listener);
  return () => {
    removeEventListener<[VaultimeStatusEvent]>(
      "vaultime_status_changed",
      listener,
    );
  };
}

/** Subscribe to ``vaultime_state_changed`` (the WHOLE snapshot);
 * returns the disposer to call on unmount. */
export function onStateChanged(
  listener: (snapshot: StateSnapshot) => void,
): () => void {
  addEventListener<[StateSnapshot]>("vaultime_state_changed", listener);
  return () => {
    removeEventListener<[StateSnapshot]>("vaultime_state_changed", listener);
  };
}

/** Subscribe to actionable backend notifications for Steam toast display. */
export function onNotification(
  listener: (notification: VaultimeNotification) => void,
): () => void {
  addEventListener<[VaultimeNotification]>("vaultime_notification", listener);
  return () => {
    removeEventListener<[VaultimeNotification]>(
      "vaultime_notification",
      listener,
    );
  };
}