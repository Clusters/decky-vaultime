#!/usr/bin/env node
// SPDX-License-Identifier: GPL-3.0-only
// SPDX-FileCopyrightText: 2026 Clusters
//
// DEV TOOL — never ships inside the plugin. Pure-logic tests for
// src/faults.ts (Piece 10): NO test framework — this plain node script
// compiles the helper with the REPO's TypeScript into a temp dir
// (--module esnext --target es2022), imports the compiled module and
// asserts the fault-state cases (same pattern as dev/test_format.mjs).
//
// Run:  node dev/test_faults.mjs
// Exit code 0 = every case PASS, non-zero = at least one FAIL (or the
// compile/import failed).

import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { tmpdir } from "node:os";
import { fileURLToPath, pathToFileURL } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = join(HERE, "..");
const SOURCE = join(REPO_ROOT, "src", "faults.ts");
const TSC_BIN = join(REPO_ROOT, "node_modules", "typescript", "bin", "tsc");

let failures = 0;

function check(name, actual, expected) {
  const ok = actual === expected;
  if (!ok) {
    failures += 1;
  }
  console.log(
    `${ok ? "PASS" : "FAIL"} ${name}` +
      (ok ? "" : ` — got ${JSON.stringify(actual)}, expected ${JSON.stringify(expected)}`),
  );
}

function checkContains(name, actual, needles) {
  const missing = needles.filter((needle) => !actual.includes(needle));
  const ok = missing.length === 0;
  if (!ok) {
    failures += 1;
  }
  console.log(
    `${ok ? "PASS" : "FAIL"} ${name}` +
      (ok
        ? ""
        : ` — got ${JSON.stringify(actual)}, missing ${JSON.stringify(missing)}`),
  );
}

function checkNotContains(name, actual, needles) {
  const found = needles.filter((needle) => actual.includes(needle));
  const ok = found.length === 0;
  if (!ok) {
    failures += 1;
  }
  console.log(
    `${ok ? "PASS" : "FAIL"} ${name}` +
      (ok
        ? ""
        : ` — got ${JSON.stringify(actual)}, unexpectedly contains ${JSON.stringify(found)}`),
  );
}

// --- fixtures (the wire shapes from src/types.ts / state_hub.py) ------

/** One unit exit as state_hub._unit_slice relays it. */
function unitExit(outcome, exitCode = null, detail = "") {
  return { outcome, exit_code: exitCode, detail };
}

/** One start/stop RPC return, including its hub-only internal_error. */
function callResult(outcome, detail = "", exitCode = null) {
  return { outcome, exit_code: exitCode, detail, blocked_by: [] };
}

/** A full, well-formed snapshot; overrides replace whole slices. */
function snapshotFixture(overrides = {}) {
  return {
    setup: { state: "ok", version: "0.9.0", path: "/home/deck/Vaultime.AppImage" },
    unit: { running: false, adopted: false, last_exit: null },
    status: null,
    poll: { outcome: "ok", consecutive_failures: 0 },
    preflight: null,
    load: null,
    advice: "",
    ...overrides,
  };
}

// A real status slice (the "status slice present" arm of the
// status-independence checks below).
const STATUS_PRESENT = {
  version: "0.9.0",
  running: [
    { title: "Celeste", runtime_ms: 3600000, active_ms: 3000000, idle_ms: 600000 },
  ],
  played_today_ms: 3600000,
  played_recent_ms: 7200000,
  recent_days: 7,
  key_waits: false,
};

// One preflight check result (preflight.CheckResult via
// state_hub._preflight_slice).
function checkResult(overrides) {
  return {
    name: "data_folder",
    state: "pass",
    predicted_exit: null,
    detail: "",
    display: null,
    free_hint: null,
    ...overrides,
  };
}

// Compile src/faults.ts with the repo's tsc into a fresh temp dir.
const outDir = mkdtempSync(join(tmpdir(), "vaultime-faults-"));
try {
  if (!existsSync(TSC_BIN)) {
    throw new Error(`repo tsc not found at ${TSC_BIN} (run pnpm install)`);
  }
  // --skipLibCheck: faults.ts is self-contained pure code (type-only
  // import of src/types.ts); the flag keeps unrelated auto-included
  // @types/* declaration noise from failing the compile of THIS file.
  execFileSync(
    process.execPath,
    [
      TSC_BIN,
      SOURCE,
      "--module",
      "esnext",
      "--target",
      "es2022",
      "--skipLibCheck",
      "--outDir",
      outDir,
    ],
    { stdio: ["ignore", "pipe", "pipe"] },
  );
  // The temp dir sits outside the repo's package.json ("type": "module"),
  // so mark it ESM explicitly for node to import the compiled .js.
  writeFileSync(join(outDir, "package.json"), '{"type": "module"}\n');

  const {
    humanMessage,
    visibleFault,
    trackerStatusState,
    startDisabledReason,
    stopDisabledReason,
    setupChecklist,
    preflightLines,
  } = await import(pathToFileURL(join(outDir, "faults.js")).href);

  // --- humanMessage: ALL 17 StartOutcome values (supervisor.py) -------
  // The 7 "silent" outcomes render ""; the 10 worded ones render their
  // exact QAM line.
  const OUTCOME_CASES = [
    // -- worded (10) --
    ["already_counting", "Another Vaultime is already counting — never start a second one."],
    ["retry_soon", "A tracker was still quitting — start again in a moment."],
    ["refused_no_data_folder", "Vaultime has no data folder yet — open it once in Desktop Mode first."],
    ["refused_db_restore", "Vaultime's database needs attention — open Vaultime in Desktop Mode."],
    ["refused_no_session_bus", "No session bus here — the tracker must run in the player's desktop session."],
    ["refused_wrong_display", "Gamescope's display not found — start the tracker from Game Mode."],
    ["failed", "Vaultime stopped with an error."],
    ["start_error", "The tracker could not be started."],
    ["stop_error", "The tracker could not be stopped."],
    ["unknown_exit", "The tracker ended with an unreadable status."],
    // -- silent (7): self-evident in the buttons, or rendered in their
    //    own sections (preflight/setup) --
    ["preflight_blocked", ""],
    ["launch_json_not_ok", ""],
    ["already_running", ""],
    ["started", ""],
    ["ended_ok", ""],
    ["stopped", ""],
    ["not_running", ""],
  ];
  check("humanMessage table covers all 17 outcome values", OUTCOME_CASES.length, 17);
  for (const [outcome, expected] of OUTCOME_CASES) {
    check(
      `humanMessage(${outcome})`,
      humanMessage(unitExit(outcome, 13, "some detail — journalctl --user -u vaultime-game-mode")),
      expected,
    );
  }
  check("humanMessage(null) == ''", humanMessage(null), "");
  check(
    "humanMessage(internal_error) has a call-result line",
    humanMessage(unitExit("internal_error", null, "hub detail")),
    "Vaultime could not complete the request.",
  );
  check(
    "humanMessage(stop_error) has a visible stop-failure line",
    humanMessage(unitExit("stop_error", null, "bus down")),
    "The tracker could not be stopped.",
  );

  // --- visibleFault: immediate RPC outcomes and stale snapshot faults ---
  const spawnDetail = "systemd-run could not be started: missing";
  const spawnFault = visibleFault(
    snapshotFixture(),
    callResult("start_error", spawnDetail),
  );
  check(
    "visibleFault shows a returned start_error immediately",
    spawnFault.message,
    "The tracker could not be started.",
  );
  check("visibleFault keeps the returned start_error detail", spawnFault.detail, spawnDetail);

  const internalFault = visibleFault(
    snapshotFixture(),
    callResult("internal_error", "hub exploded"),
  );
  check(
    "visibleFault shows a returned hub internal_error immediately",
    internalFault.message,
    "Vaultime could not complete the request.",
  );
  check("visibleFault keeps the internal_error detail", internalFault.detail, "hub exploded");

  const staleSnapshot = snapshotFixture({
    unit: {
      running: false,
      adopted: false,
      last_exit: unitExit("failed", 1, "old exit detail"),
    },
    advice: "start again in ~10 s",
  });
  const newerSpawnFault = visibleFault(
    staleSnapshot,
    callResult("start_error", spawnDetail),
  );
  check(
    "visibleFault prefers the newer RPC fault over a stale snapshot fault",
    newerSpawnFault.message,
    "The tracker could not be started.",
  );
  check(
    "visibleFault uses the newer RPC detail",
    newerSpawnFault.detail,
    spawnDetail,
  );
  const silentResultFallback = visibleFault(
    staleSnapshot,
    callResult("started"),
  );
  check(
    "visibleFault falls back to the snapshot fault for a silent result",
    silentResultFallback.message,
    "Vaultime stopped with an error.",
  );
  check(
    "visibleFault falls back to the snapshot detail",
    silentResultFallback.detail,
    "old exit detail",
  );

  const runningStaleSnapshot = snapshotFixture({
    unit: {
      running: true,
      adopted: false,
      last_exit: unitExit("failed", 1, "old exit detail"),
    },
    advice: "start again in ~10 s",
  });
  const suppressed = visibleFault(runningStaleSnapshot);
  check("visibleFault suppresses stale fault while running", suppressed.message, "");
  check("visibleFault suppresses stale detail while running", suppressed.detail, "");
  check("visibleFault suppresses stale advice while running", suppressed.advice, "");
  const afterSuccessfulRestart = visibleFault(
    runningStaleSnapshot,
    callResult("started"),
  );
  check(
    "visibleFault suppresses stale fault after a successful restart",
    afterSuccessfulRestart.message,
    "",
  );
  check(
    "visibleFault suppresses stale advice after a successful restart",
    afterSuccessfulRestart.advice,
    "",
  );

  // --- trackerStatusState: null status is not always 'not running' ------
  const runningUnit = { running: true, adopted: false, last_exit: null };
  const idleUnit = { running: false, adopted: false, last_exit: null };
  check(
    "trackerStatusState(status present) == 'available'",
    trackerStatusState(snapshotFixture({ status: STATUS_PRESENT })),
    "available",
  );
  check(
    "trackerStatusState(status present) ignores poll failure",
    trackerStatusState(
      snapshotFixture({
        status: STATUS_PRESENT,
        unit: runningUnit,
        poll: { outcome: "timeout", consecutive_failures: 2 },
      }),
    ),
    "available",
  );
  check(
    "trackerStatusState(running + timeout) == 'unavailable'",
    trackerStatusState(
      snapshotFixture({
        unit: runningUnit,
        poll: { outcome: "timeout", consecutive_failures: 1 },
      }),
    ),
    "unavailable",
  );
  check(
    "trackerStatusState(running + missing socket) == 'unavailable'",
    trackerStatusState(
      snapshotFixture({
        unit: runningUnit,
        poll: { outcome: "connect_error", consecutive_failures: 1 },
      }),
    ),
    "unavailable",
  );
  check(
    "trackerStatusState(idle + ok) == 'inactive'",
    trackerStatusState(snapshotFixture({ unit: idleUnit })),
    "inactive",
  );
  check(
    "trackerStatusState(idle + timeout) == 'unavailable'",
    trackerStatusState(
      snapshotFixture({
        unit: idleUnit,
        poll: { outcome: "timeout", consecutive_failures: 1 },
      }),
    ),
    "unavailable",
  );
  check(
    "trackerStatusState(no poll yet) == 'pending'",
    trackerStatusState(
      snapshotFixture({
        unit: idleUnit,
        poll: { outcome: null, consecutive_failures: 0 },
      }),
    ),
    "pending",
  );
  for (const outcome of ["no_answer", "protocol_null", "bad_data"]) {
    check(
      `trackerStatusState(abnormal poll ${outcome}) == 'unavailable'`,
      trackerStatusState(
        snapshotFixture({
          unit: idleUnit,
          poll: { outcome, consecutive_failures: 1 },
        }),
      ),
      "unavailable",
    );
  }

  // Wording probes (the required phrasing anchors).
  checkContains(
    "humanMessage(refused_no_data_folder) mentions Desktop Mode",
    humanMessage(unitExit("refused_no_data_folder", 10)),
    ["Desktop Mode"],
  );
  checkContains(
    "humanMessage(already_counting) says 'already counting'",
    humanMessage(unitExit("already_counting", 13)),
    ["already counting"],
  );
  checkContains(
    "humanMessage(retry_soon) says 'moment'",
    humanMessage(unitExit("retry_soon", 15)),
    ["moment"],
  );

  // --- startDisabledReason --------------------------------------------
  // ok + idle -> enabled (null), with NO status slice and WITH one —
  // the answer must not depend on the status slice.
  check(
    "startDisabledReason(ok+idle, status null) == null",
    startDisabledReason(snapshotFixture()),
    null,
  );
  check(
    "startDisabledReason(ok+idle, status present) == null (status-independent)",
    startDisabledReason(snapshotFixture({ status: STATUS_PRESENT })),
    null,
  );
  // unit.running -> "Already counting." (first rule, wins over setup).
  check(
    "startDisabledReason(unit.running) == 'Already counting.'",
    startDisabledReason(
      snapshotFixture({ unit: { running: true, adopted: false, last_exit: null } }),
    ),
    "Already counting.",
  );
  check(
    "startDisabledReason(unit.running, status present) == 'Already counting.' (status-independent)",
    startDisabledReason(
      snapshotFixture({
        unit: { running: true, adopted: false, last_exit: null },
        status: STATUS_PRESENT,
      }),
    ),
    "Already counting.",
  );
  // setup states block start with their own message (status-independent:
  // same answer with status null and status present).
  const SETUP_CASES = [
    ["missing", "Vaultime is not set up for Game Mode yet — see the setup steps below."],
    ["unparsable", "Vaultime's launch.json is not usable — open Vaultime once in Desktop Mode."],
    ["not_executable", "Vaultime's launch.json is not usable — open Vaultime once in Desktop Mode."],
  ];
  for (const [state, expected] of SETUP_CASES) {
    const setup = { state, version: null, path: null };
    check(
      `startDisabledReason(setup ${state}) != null`,
      startDisabledReason(snapshotFixture({ setup })) !== null,
      true,
    );
    check(
      `startDisabledReason(setup ${state}) exact wording`,
      startDisabledReason(snapshotFixture({ setup })),
      expected,
    );
    check(
      `startDisabledReason(setup ${state}, status present) — status-independent`,
      startDisabledReason(snapshotFixture({ setup, status: STATUS_PRESENT })),
      expected,
    );
  }

  // --- stopDisabledReason ---------------------------------------------
  check(
    "stopDisabledReason(not running) == 'Nothing is running.'",
    stopDisabledReason(snapshotFixture()),
    "Nothing is running.",
  );
  check(
    "stopDisabledReason(running) == null",
    stopDisabledReason(
      snapshotFixture({ unit: { running: true, adopted: false, last_exit: null } }),
    ),
    null,
  );

  // --- setupChecklist ---------------------------------------------------
  const CHECKLIST_TEXTS = [
    "Download Vaultime.AppImage from vaultime.org",
    "Keep it somewhere in your home folder",
    "Make it executable (chmod +x)",
    "Open Vaultime once in Desktop Mode — it registers itself for Game Mode",
  ];
  // state "ok": exactly the 4th step done (the ONLY live flip).
  const okList = setupChecklist({ state: "ok", version: "0.9.0", path: "/home/deck/Vaultime.AppImage" });
  check("setupChecklist(ok).length == 4", okList.length, 4);
  check(
    "setupChecklist(ok): steps 1-3 always done:false",
    okList.slice(0, 3).every((item) => item.done === false),
    true,
  );
  check("setupChecklist(ok): 4th step done:true", okList[3].done, true);
  check(
    "setupChecklist(ok): texts exact",
    JSON.stringify(okList.map((item) => item.text)),
    JSON.stringify(CHECKLIST_TEXTS),
  );
  // state "missing": nothing done.
  const missingList = setupChecklist({ state: "missing", version: null, path: null });
  check("setupChecklist(missing).length == 4", missingList.length, 4);
  check(
    "setupChecklist(missing): no step done",
    missingList.every((item) => item.done === false),
    true,
  );
  // The other non-ok states behave like "missing" (no live flip).
  for (const state of ["unparsable", "not_executable", null]) {
    check(
      `setupChecklist(${String(state)}): no step done`,
      setupChecklist({ state, version: null, path: null }).every((item) => item.done === false),
      true,
    );
  }

  // --- preflightLines ----------------------------------------------------
  // FAIL(data_folder, predicted 10): one line, human name + exit code.
  const failLines = preflightLines({
    ok: false,
    results: [
      checkResult({
        name: "data_folder",
        state: "fail",
        predicted_exit: 10,
        detail: "data folder /home/deck/.local/share/com.vaultime.app does not exist",
      }),
    ],
  });
  check("preflightLines(FAIL data_folder): one line", failLines.length, 1);
  checkContains(
    "preflightLines(FAIL data_folder): human name + predicted exit",
    failLines[0],
    ["data folder", "10"],
  );
  // WARN(disk, 500 MB free vs 600 MB needed): one line — "Disk", the
  // human sizes, and NEVER portrayed as blocking (no "blocked"/"exit").
  const warnLines = preflightLines({
    ok: true,
    results: [
      checkResult({
        name: "disk",
        state: "warn",
        detail: "only 500000000 bytes free, 600000000 needed",
        free_hint: { bytes_free: 500000000, bytes_needed: 600000000 },
      }),
    ],
  });
  check("preflightLines(WARN disk): one line", warnLines.length, 1);
  checkContains(
    "preflightLines(WARN disk): says 'Disk' with human sizes",
    warnLines[0],
    ["Disk", "500 MB", "600 MB"],
  );
  checkNotContains(
    "preflightLines(WARN disk): never 'blocked', never 'exit'",
    warnLines[0],
    ["blocked", "exit"],
  );
  // null -> no lines at all.
  check("preflightLines(null) == []", JSON.stringify(preflightLines(null)), "[]");
  // PASS/UNKNOWN produce no lines (they block nothing, say nothing).
  check(
    "preflightLines(PASS + UNKNOWN) == []",
    JSON.stringify(
      preflightLines({
        ok: true,
        results: [
          checkResult({ name: "session_bus", state: "pass" }),
          checkResult({ name: "disk", state: "unknown", free_hint: { bytes_free: 500000000, bytes_needed: null } }),
        ],
      }),
    ),
    "[]",
  );
  // A WARN without usable free_hint numbers still says the base line.
  checkContains(
    "preflightLines(WARN disk, no free_hint): base line only",
    preflightLines({
      ok: true,
      results: [checkResult({ name: "disk", state: "warn" })],
    })[0],
    ["Disk is tight"],
  );
  // An unexpected check name falls back to the raw backend value.
  checkContains(
    "preflightLines(FAIL unknown-name): raw name fallback",
    preflightLines({
      ok: false,
      results: [checkResult({ name: "future_check", state: "fail", predicted_exit: 99 })],
    })[0],
    ["future_check", "99"],
  );
} catch (error) {
  failures += 1;
  // tsc writes its diagnostics to STDOUT — show both streams.
  const detail =
    [error?.stdout?.toString(), error?.stderr?.toString()]
      .filter(Boolean)
      .join("\n") || error;
  console.error("FAIL test harness:", detail);
} finally {
  rmSync(outDir, { recursive: true, force: true });
}

if (failures > 0) {
  console.error(`${failures} case(s) FAILED`);
  process.exit(1);
}
console.log("ALL PASS");