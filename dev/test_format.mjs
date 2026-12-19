#!/usr/bin/env node
// SPDX-License-Identifier: GPL-3.0-only
// SPDX-FileCopyrightText: 2026 Clusters
//
// DEV TOOL — never ships inside the plugin. Pure-logic tests for
// src/format.ts (Piece 9): NO test framework — this plain node script
// compiles the helper with the REPO's TypeScript into a temp dir
// (--module esnext --target es2022), imports the compiled module and
// asserts the formatting cases.
//
// Run:  node dev/test_format.mjs
// Exit code 0 = every case PASS, non-zero = at least one FAIL (or the
// compile/import failed).

import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { tmpdir } from "node:os";
import { fileURLToPath, pathToFileURL } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = join(HERE, "..");
const SOURCE = join(REPO_ROOT, "src", "format.ts");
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

// Compile src/format.ts with the repo's tsc into a fresh temp dir.
const outDir = mkdtempSync(join(tmpdir(), "vaultime-format-"));
try {
  if (!existsSync(TSC_BIN)) {
    throw new Error(`repo tsc not found at ${TSC_BIN} (run pnpm install)`);
  }
  // --skipLibCheck: format.ts is self-contained pure code; the flag
  // keeps unrelated auto-included @types/* declaration noise (undici-
  // types, csstype, webpack) from failing the compile of THIS file.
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

  const { formatDuration, formatRecent, runningLabel } = await import(
    pathToFileURL(join(outDir, "format.js")).href
  );

  // formatDuration: h/m granularity, floor, no seconds; minutes
  // zero-padded when hours are shown; "0m" for 0.
  check("formatDuration(0) == '0m'", formatDuration(0), "0m");
  check(
    "formatDuration(45000) == '0m' (floor: 45 s is 0 m)",
    formatDuration(45000),
    "0m",
  );
  check(
    "formatDuration(3725000) == '1h 02m'",
    formatDuration(3725000),
    "1h 02m",
  );
  check("formatDuration(60000) == '1m'", formatDuration(60000), "1m");
  check(
    "formatDuration(3599999) == '59m'",
    formatDuration(3599999),
    "59m",
  );
  check(
    "formatDuration(7650000) == '2h 07m'",
    formatDuration(7650000),
    "2h 07m",
  );
  check(
    "formatDuration(73860000) == '20h 31m'",
    formatDuration(73860000),
    "20h 31m",
  );
  check(
    "formatDuration(3661000) == '1h 01m' (zero-padded minutes)",
    formatDuration(3661000),
    "1h 01m",
  );

  // runningLabel: a null title renders as "Hidden game" (hard rule —
  // never guess a game); a real title passes through untouched.
  check("runningLabel(null) == 'Hidden game'", runningLabel(null), "Hidden game");
  check(
    "runningLabel('Celeste') == 'Celeste'",
    runningLabel("Celeste"),
    "Celeste",
  );

  // formatRecent: "Xh Ym in the last N days" style.
  checkContains(
    "formatRecent(7650000, 7) contains '2h 07m' and '7 days'",
    formatRecent(7650000, 7),
    ["2h 07m", "7 days"],
  );
  check(
    "formatRecent(3600000, 1) == '1h 00m in the last 1 day'",
    formatRecent(3600000, 1),
    "1h 00m in the last 1 day",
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