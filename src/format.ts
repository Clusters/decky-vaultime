// PURE formatting helpers for the QAM panel — no React, no imports, no
// state, no I/O. The frontend computes NOTHING beyond these string
// formats (hard rule): Vaultime's raw ms go in, display strings come
// out; nothing is invented, aggregated or reformatted.

/** Raw ms -> h/m granularity, FLOORED (no seconds): 0 -> "0m";
 * 42*60000 -> "42m"; 3725000 -> "1h 02m"; minutes zero-padded to two
 * digits when hours are shown. */
export function formatDuration(ms: number): string {
  const totalMinutes = Math.floor(ms / 60000);
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  if (hours === 0) {
    return `${minutes}m`;
  }
  return `${hours}h ${String(minutes).padStart(2, "0")}m`;
}

/** The recent-play window, as Vaultime reports it: raw ms + the day
 * count from the status, rendered "12h 30m in the last 7 days" style. */
export function formatRecent(ms: number, days: number): string {
  const dayWord = days === 1 ? "day" : "days";
  return `${formatDuration(ms)} in the last ${days} ${dayWord}`;
}

/** A running entry's title, or "Hidden game" when Vaultime hides it
 * (null title — hard rule: never guess a game, never invent a number). */
export function runningLabel(title: string | null): string {
  return title ?? "Hidden game";
}