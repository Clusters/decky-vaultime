// PURE fault-state helpers for the QAM panel (Piece 10): NO React, no
// @decky imports, no I/O — plain functions over the snapshot slices
// (src/types.ts mirrors state_hub.py's get_state schema). The frontend
// computes NOTHING about the world (hard rule): every string here is a
// fixed English literal mapped from a backend fact — no invented
// numbers, no guessed games, no re-diagnosis.

import type {
  PreflightSlice,
  SetupSlice,
  StateSnapshot,
  SupervisorCallResult,
  UnitExit,
} from "./types";

// The supervisor outcomes (supervisor.StartOutcome .values —
// supervisor.py lines 193-216) that get a human line. The seven SILENT
// outcomes are deliberately absent and render "": already_running /
// not_running are self-evident in the buttons, and the
// preflight/setup states render in their own sections below.
// The hub's "internal_error" fallback is not a supervisor outcome, but
// it is a real outcome returned by start/stop; give that returned result
// a calm human line too. Anything else outside this map renders "" — the
// panel never re-diagnoses what it was not told.
//
// The backend's detail ALREADY carries the journalctl pointer
// (supervisor.JOURNAL_HINT, appended by supervisor._result); the
// controls show that detail as a secondary line (src/controls.tsx) —
// it is NOT duplicated here.
const HUMAN_MESSAGES: Record<string, string> = {
  already_counting:
    "Another Vaultime is already counting — never start a second one.",
  retry_soon: "A tracker was still quitting — start again in a moment.",
  refused_no_data_folder:
    "Vaultime has no data folder yet — open it once in Desktop Mode first.",
  refused_db_restore:
    "Vaultime's database needs attention — open Vaultime in Desktop Mode.",
  refused_no_session_bus:
    "No session bus here — the tracker must run in the player's desktop session.",
  refused_wrong_display:
    "Gamescope's display not found — start the tracker from Game Mode.",
  failed: "Vaultime stopped with an error.",
  start_error: "The tracker could not be started.",
  stop_error: "The tracker could not be stopped.",
  unknown_exit: "The tracker ended with an unreadable status.",
  pin_changed:
    "The Vaultime binary named by launch.json changed — confirm it in the panel before starting.",
  internal_error: "Vaultime could not complete the request.",
};

/** One plain-English line for the last unit result — "" when there is
 * nothing to say (no exit yet, a silent outcome, or anything the map
 * does not know). */
export function humanMessage(lastExit: UnitExit | null): string {
  if (lastExit === null) {
    return "";
  }
  return HUMAN_MESSAGES[lastExit.outcome] ?? "";
}

export interface VisibleFault {
  message: string;
  detail: string;
  advice: string;
}

/** Combine the latest start/stop result with the snapshot's exit fault.
 *
 * A spawn-time START_ERROR and a hub internal_error can be returned by
 * the RPC without being recorded in unit.last_exit. Keep that returned
 * result as the immediate fault when it has a human message, rather than
 * waiting for a refetch that cannot contain it. A silent result falls
 * back to the snapshot fault. While the unit is running, suppress the
 * snapshot's old exit fault and retry advice: a successful restart may
 * not have cleared last_exit yet. An immediate RPC error is still shown,
 * since it describes the request that just happened.
 */
export function visibleFault(
  snapshot: StateSnapshot,
  callResult: SupervisorCallResult | null = null,
): VisibleFault {
  const running = snapshot.unit?.running === true;
  const lastExit = snapshot.unit?.last_exit ?? null;
  const immediateExit: UnitExit | null =
    callResult === null
      ? null
      : {
          outcome: callResult.outcome,
          exit_code: callResult.exit_code,
          detail: callResult.detail,
        };
  const immediateMessage = humanMessage(immediateExit);
  const useImmediate = immediateMessage !== "";
  const snapshotMessage = running ? "" : humanMessage(lastExit);

  return {
    message: useImmediate ? immediateMessage : snapshotMessage,
    detail: useImmediate
      ? immediateExit?.detail ?? ""
      : running
        ? ""
        : lastExit?.detail ?? "",
    advice: running ? "" : snapshot.advice ?? "",
  };
}

export type TrackerStatusState =
  | "available"
  | "inactive"
  | "unavailable"
  | "pending";

/** Classify a missing status without confusing unit state and poll health.
 *
 * A present status is always renderable. With no status, an inactive
 * unit plus a completed OK poll means there is simply no tracker to
 * report. A running unit, or a failed/abnormal poll, means status is
 * unavailable — not that the tracker is stopped. Before the first poll
 * finishes, report pending instead of making either claim.
 */
export function trackerStatusState(snapshot: StateSnapshot): TrackerStatusState {
  if (snapshot.status !== null && snapshot.status !== undefined) {
    return "available";
  }
  const pollOutcome = snapshot.poll?.outcome ?? null;
  if (pollOutcome === null) {
    return "pending";
  }
  if (snapshot.unit?.running === true) {
    return "unavailable";
  }
  return pollOutcome === "ok" ? "inactive" : "unavailable";
}

// Start-button rules — derived ONLY from the snapshot slices, in this
// order:
//
// 1. unit.running -> "Already counting." (the unit is up; a second
//    start would be refused by Vaultime with exit 13 anyway).
// 2. setup.state "missing" -> not set up for Game Mode yet;
//    "unparsable" / "not_executable" -> launch.json unusable. Both
//    block start (the backend would answer launch_json_not_ok anyway —
//    the panel just says it first, in human terms).
// 3. setup.state null (the watcher has not read launch.json YET) does
//    NOT block: the backend re-reads launch.json fresh at EVERY start
//    (supervisor._start_inner — TOCTOU) and answers for itself;
//    claiming a setup state the panel has not been told would be
//    guessing.
// 4. poll.outcome NOT "ok" and NOT null does NOT block start — the
//    status socket and the unit are independent (the tracker can run
//    fine while the poller is mid-failure-streak). Deliberately NOT a
//    rule here.
export function startDisabledReason(s: StateSnapshot): string | null {
  if (s.unit?.running === true) {
    return "Already counting.";
  }
  const state = s.setup?.state ?? null;
  if (state === "missing") {
    return "Vaultime is not set up for Game Mode yet — see the setup steps below.";
  }
  if (state === "unparsable" || state === "not_executable") {
    return "Vaultime's launch.json is not usable — open Vaultime once in Desktop Mode.";
  }
  return null;
}

/** Stop-button rules: the unit must be up to be stoppable; otherwise a
 * calm "Nothing is running." (stopping an inactive transient unit is
 * NOT an error for the backend — supervisor.stop maps it to
 * not_running — so the button simply does not pretend otherwise). */
export function stopDisabledReason(s: StateSnapshot): string | null {
  return s.unit?.running === true ? null : "Nothing is running.";
}

// The four setup steps. The first three are ALWAYS done:false — the
// plugin cannot and must NOT verify them (it never touches the
// AppImage: hard rule — it only ever starts what launch.json names).
// The fourth is the ONLY live flip: done exactly when launch.json is
// OK (setup.state === "ok"), i.e. the player opened Vaultime once in
// Desktop Mode and it registered itself for Game Mode.
export function setupChecklist(
  setup: SetupSlice,
): { text: string; done: boolean }[] {
  const registered = setup?.state === "ok";
  return [
    {
      text: "Download Vaultime.AppImage from vaultime.org",
      done: false,
    },
    {
      text: "Keep it somewhere in your home folder",
      done: false,
    },
    {
      text: "Make it executable (chmod +x)",
      done: false,
    },
    {
      text:
        "Open Vaultime once in Desktop Mode — it registers itself for Game Mode",
      done: registered,
    },
  ];
}

// Human names for the preflight checks (preflight.CheckName .values —
// preflight.py lines 154-160). An unexpected name falls back to the
// raw value the backend sent (never invent a name).
const CHECK_NAMES: Record<string, string> = {
  data_folder: "Vaultime's data folder",
  session_bus: "Session bus",
  gamescope_display: "Gamescope display",
  disk: "Free disk",
};

// Bytes -> human size, decimal MB/GB floored to one decimal ("500 MB",
// "1.5 GB", never "500.0 MB"): this only FORMATS bytes the backend
// sent (free_hint), exactly like src/format.ts formats ms — no number
// is invented. Flooring never OVERSTATES free space (the tight-disk
// warning errs calm).
function formatBytes(bytes: number): string {
  const gb = bytes / 1_000_000_000;
  if (gb >= 1) {
    return `${trimDecimal(Math.floor(gb * 10) / 10)} GB`;
  }
  const mb = bytes / 1_000_000;
  if (mb >= 1) {
    return `${trimDecimal(Math.floor(mb * 10) / 10)} MB`;
  }
  return `${Math.floor(bytes / 1000)} kB`;
}

/** 500 -> "500"; 1.5 -> "1.5" (one decimal, trailing ".0" stripped). */
function trimDecimal(value: number): string {
  return value.toFixed(1).replace(/\.0$/, "");
}

/** One free_hint number, human-sized — null when it is absent or not
 * a usable number (defensive: either field may be null when unknown,
 * preflight.CheckResult.free_hint). */
function humanSize(bytes: number | null | undefined): string | null {
  if (typeof bytes !== "number" || !Number.isFinite(bytes) || bytes < 0) {
    return null;
  }
  return formatBytes(bytes);
}

// One line per NON-PASS preflight result, in the order the backend
// sent them (preflight reports every check, one FAIL never stops the
// others):
//
// - FAIL -> "<human check name> failed" + ", Vaultime would exit
//   <predicted_exit>" (the exit clause only when the check carries a
//   predicted code — a FAIL without one never invents "exit null").
// - WARN (disk only — preflight.py: a too-full disk only DEGRADES
//   Vaultime to running from the mount, it NEVER fails and NEVER
//   blocks) -> the tight-disk line, with the free_hint sizes when the
//   backend sent them. Warn is NEVER portrayed as blocking.
// - PASS / UNKNOWN -> no line (they block nothing and say nothing).
export function preflightLines(preflight: PreflightSlice | null): string[] {
  const lines: string[] = [];
  for (const result of preflight?.results ?? []) {
    if (result.state === "fail") {
      const name = CHECK_NAMES[result.name] ?? result.name;
      let line = `${name} failed`;
      if (typeof result.predicted_exit === "number") {
        line += `, Vaultime would exit ${result.predicted_exit}`;
      }
      lines.push(line);
    } else if (result.state === "warn") {
      const parts: string[] = [];
      const free = humanSize(result.free_hint?.bytes_free);
      const needed = humanSize(result.free_hint?.bytes_needed);
      if (free !== null) {
        parts.push(`${free} free`);
      }
      if (needed !== null) {
        parts.push(`${needed} needed`);
      }
      const sizes = parts.length > 0 ? ` (${parts.join(", ")})` : "";
      lines.push(
        `Disk is tight — Vaultime may run from the mount with worse quit guarantees${sizes}.`,
      );
    }
  }
  return lines;
}