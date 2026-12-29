// TS mirror of the backend payload shapes. The source of truth is
// state_hub.py (Piece 8): its module docstring + get_state() and the
// *_slice()/_status_to_dict()/_result_to_dict() serializers. The
// frontend ONLY renders what the backend sends (hard rule: no
// aggregation, no detection, no time math beyond formatting) — these
// types describe the wire shapes, nothing more.

// --- status_client.py: the status object ----------------------------------

/** One running game, as Vaultime reports it (status_client.GameStatus,
 * relayed by state_hub._status_to_dict). ``title`` is null when the game
 * is hidden from the tracker — the panel renders it as "Hidden game"
 * (hard rule: never guess a game). */
export interface VaultimeGameStatus {
  title: string | null;
  runtime_ms: number;
  active_ms: number;
  idle_ms: number;
}

/** The last-good VaultimeStatus as the EXACT nested dict Vaultime sent
 * (status_client.VaultimeStatus via state_hub._status_to_dict): every
 * field the contract names, hidden entries keeping their null title, ms
 * stay RAW ms. Or null before the first good tick. */
export interface VaultimeStatus {
  version: string;
  running: VaultimeGameStatus[];
  played_today_ms: number;
  played_recent_ms: number;
  recent_days: number;
  key_waits: boolean;
}

// --- event payloads (state_hub.py module docstring) ------------------------

/** Payload of ``vaultime_status_changed``: ``{"status": <nested dict>}``
 * on every poller update. The poller fires on_update only with a model,
 * so on this event status is never null in practice — typed nullable to
 * match the docstring's shape; the panel handles null anyway. */
export interface VaultimeStatusEvent {
  status: VaultimeStatus | null;
}

// --- the snapshot (state_hub.get_state()) ----------------------------------

/** launch.json state (launchjson.LaunchState .value); null = not read
 * yet — state_hub._setup_slice before the watcher's first tick (distinct
 * from "missing"). */
export type SetupState =
  | "ok"
  | "missing"
  | "unparsable"
  | "not_executable"
  | null;

/** The launch.json slice (state_hub._setup_slice). */
export interface SetupSlice {
  state: SetupState;
  version: string | null;
  path: string | null;
  /** launchpin state: null = unknown/no pinning, "unpinned" = first
   * trust not yet recorded, "match", "changed" = binary differs from
   * the pin and needs user confirmation before starting. */
  pin: "unpinned" | "match" | "changed" | null;
}

/** One unit exit, as state_hub._unit_slice relays it: ``outcome`` is a
 * supervisor.StartOutcome .value string (preflight_blocked,
 * launch_json_not_ok, already_running, started, ended_ok, failed,
 * refused_no_data_folder, refused_db_restore, refused_no_session_bus,
 * already_counting, refused_wrong_display, retry_soon, unknown_exit,
 * start_error, stopped, not_running — see supervisor.py); ``exit_code``
 * is Vaultime's exit code when one is known, null otherwise. ``stop_error``
 * is the visible systemctl stop-failure outcome. */
export interface UnitExit {
  outcome: string;
  exit_code: number | null;
  detail: string;
}

/** The systemd-user unit slice (state_hub._unit_slice). */
export interface UnitSlice {
  running: boolean;
  adopted: boolean;
  last_exit: UnitExit | null;
}

/** The status-poll slice (state_hub._poll_slice): ``outcome`` is a
 * status_client.StatusOutcome .value string (ok, protocol_null,
 * no_answer, timeout, connect_error, bad_data) or null before the first
 * tick finished; ``consecutive_failures`` resets on every OK. */
export interface PollSlice {
  outcome: string | null;
  consecutive_failures: number;
}

/** One preflight check result (preflight.CheckResult, relayed by
 * state_hub._preflight_slice): ``name`` is a CheckName .value
 * (data_folder, session_bus, gamescope_display, disk); ``state`` is a
 * CheckState .value (pass, fail, warn, unknown); ``predicted_exit`` is
 * the Vaultime exit code the check PREDICTS when FAIL (null otherwise);
 * ``display`` is the DISPLAY surfaced by GAMESCOPE_DISPLAY (null for
 * every other check); ``free_hint`` carries the DISK numbers
 * ``bytes_free``/``bytes_needed`` (either may be null when unknown). */
export interface PreflightCheckResult {
  name: string;
  state: string;
  predicted_exit: number | null;
  detail: string;
  display: string | null;
  free_hint: {
    bytes_free: number | null;
    bytes_needed: number | null;
  } | null;
}

/** The last start()'s preflight run (state_hub._preflight_slice) — or
 * null when no start ran preflight yet. */
export interface PreflightSlice {
  ok: boolean;
  results: PreflightCheckResult[];
}

/** What on_load did with the unit state (state_hub._load_slice):
 * ``action`` is a supervisor.LoadAction .value (adopted, clean, reaped,
 * unknown). Or null before on_load ran. */
export interface LoadSlice {
  action: string;
  detail: string;
}

export interface SettingsSlice {
  /** Plugin-owned autostart preference; not a Vaultime setting. */
  autostart: boolean;
  /** True when a state file could not be read; mutations are refused. */
  state_read_only: boolean;
  /** Persistence/read error detail, or null when the store is healthy. */
  state_error: string | null;
}

export interface VaultimeNotification {
  id: string;
  kind: "autostart_failed" | "unexpected_exit" | string;
  title: string;
  body: string;
  detail: string;
  /** Requires a user action in the QAM (rendered in red). */
  action_needed?: boolean;
  created_at: number;
}

/** The WHOLE snapshot (state_hub.get_state()): ONE JSON-serializable
 * dict; the payload of ``vaultime_state_changed`` AND the return of
 * ``vaultime_get_state``. Every value is what the backend relays — ms
 * stay raw; formatting is the panel's job.
 *
 * Note: ``vaultime_get_state`` never raises — an internal crash returns
 * ``{"detail": "<internal_error: ...>"}`` instead (state_hub
 * .call_get_state). The panel renders defensively so even that shape
 * never crashes it. */
export interface StateSnapshot {
  setup: SetupSlice;
  unit: UnitSlice;
  status: VaultimeStatus | null;
  poll: PollSlice;
  preflight: PreflightSlice | null;
  load: LoadSlice | null;
  settings: SettingsSlice;
  advice: string;
}

/** The plain-dict return of ``vaultime_start``/``vaultime_stop``
 * (state_hub._result_to_dict): one supervisor result; on an internal
 * crash the outcome is "internal_error" (the never-raise fallback).
 * Preflight rides inside the SNAPSHOT (the preflight slice), NOT in
 * this return. */
export interface SupervisorCallResult {
  outcome: string;
  exit_code: number | null;
  detail: string;
  blocked_by: string[];
  /** Present when Vaultime stopped but its autostart suppression could not be saved. */
  suppression_error?: string;
}