// The live-stats QAM panel (Piece 9): RENDERS what the backend sends and
// computes NOTHING (hard rule) — no aggregation, no detection, no time
// math beyond formatting ms into "Xh Ym" (src/format.ts). Vaultime's
// numbers are shown as they come; never invent a number, never guess a
// game (null title -> "Hidden game"). The Start/stop CONTROLS (Piece
// 10, src/controls.tsx) are composed ABOVE this stats render — the
// content is organized into status, game tracking, playtime, and version
// sections without changing the backend data or detection rules.
//
// Data flow (state_hub.py): one ``vaultime_get_state`` fetch on mount,
// then BOTH events keep the snapshot live — ``vaultime_status_changed``
// updates the status slice only; ``vaultime_state_changed`` replaces the
// whole snapshot. All transport goes through src/backend.ts (the one
// file Piece 12's live-Deck check touches).

import { useCallback, useEffect, useState } from "react";
import { PanelSection, PanelSectionRow } from "@decky/ui";
import manifest from "@decky/manifest";

import { getState, onStateChanged, onStatusChanged } from "./backend";
import VaultimeControls from "./controls";
import { trackerStatusState } from "./faults";
import { formatDuration, formatRecent, runningLabel } from "./format";
import type { StateSnapshot } from "./types";

// @decky/ui offers no alert/warning primitive (checked dist/components:
// PanelSection/Field/Item/... — no alert), so the keyring notice is a
// plainly styled warning line.
const WARNING_COLOR = "#f0ad4e";
const MUTED_COLOR = "#8e8e93";

function VaultimeStatsPanel() {
  // The WHOLE snapshot; null until the first answer arrives (loading —
  // the panel never claims a state it has not been told).
  const [snapshot, setSnapshot] = useState<StateSnapshot | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);

  useEffect(() => {
    let alive = true;

    // Fetch the snapshot once on mount; the events keep it live after.
    getState()
      .then((next) => {
        if (alive) {
          setSnapshot(next);
        }
      })
      .catch(() => {
        // The backend callables never raise for contract-level outcomes
        // (state_hub.py), so a rejection means a transport-level
        // failure: stay calm, never crash, never show a placeholder
        // number. The events below may still deliver a snapshot.
        if (alive) {
          setLoadFailed(true);
        }
      });

    const offStatus = onStatusChanged((event) => {
      if (!alive) {
        return;
      }
      // status_changed updates ONLY the status slice. If no snapshot
      // exists yet, dropping is safe: the in-flight get_state resolves
      // with the poller's status AS OF that moment (state_hub.get_state
      // reads the live poller), so the event is never lost.
      setSnapshot((prev) =>
        prev === null ? prev : { ...prev, status: event.status },
      );
    });
    const offState = onStateChanged((next) => {
      if (!alive) {
        return;
      }
      // state_changed replaces the WHOLE snapshot.
      setSnapshot(next);
    });

    return () => {
      alive = false;
      offStatus();
      offState();
    };
  }, []);

  // Re-fetch after a start/stop RPC completes (Piece 10's controls call
  // this via onChanged) so the buttons flip even before the event
  // lands — the events above keep the snapshot live regardless. Same
  // transport, same calm failure stance as the mount fetch.
  const refetch = useCallback(() => {
    getState()
      .then((next) => {
        setSnapshot(next);
      })
      .catch(() => {
        setLoadFailed(true);
      });
  }, []);

  const status = snapshot?.status ?? null;
  const versionSection = (
    <PanelSection title="Versions">
      <PanelSectionRow>
        <div style={{ color: MUTED_COLOR }}>
          Vaultime version: {status?.version ?? "not reported"}
        </div>
      </PanelSectionRow>
      <PanelSectionRow>
        <div style={{ color: MUTED_COLOR }}>
          Plugin version: {manifest.version ?? "unknown"}
        </div>
      </PanelSectionRow>
    </PanelSection>
  );

  // Piece 10: the controls render FIRST in the QAM, above the stats —
  // the content is grouped into game tracking, playtime, and version
  // sections. While the snapshot is null the controls render nothing
  // (the loading line is the honest state).
  const controls = <VaultimeControls snapshot={snapshot} onChanged={refetch} />;

  // Before the first answer: a calm loading line (or the failure line —
  // both honest, neither a placeholder number).
  if (snapshot === null) {
    return (
      <>
        {controls}
        <PanelSection title="Status">
          <PanelSectionRow>
            <div>
              {loadFailed
                ? "Vaultime status could not be loaded."
                : "Loading Vaultime status…"}
            </div>
          </PanelSectionRow>
        </PanelSection>
        {versionSection}
      </>
    );
  }

  const statusState = trackerStatusState(snapshot);

  // A missing status does not always mean an inactive tracker. In
  // particular, unit.running can be true while the first poll times out
  // or the socket is unavailable; never claim otherwise in that case.
  if (status === null) {
    if (statusState === "inactive") {
      return (
        <>
          {controls}
          <PanelSection title="Status">
            <PanelSectionRow>
              <div>Vaultime is not running</div>
            </PanelSectionRow>
          </PanelSection>
          {versionSection}
        </>
      );
    }

    if (statusState === "pending") {
      return (
        <>
          {controls}
          <PanelSection title="Status">
            <PanelSectionRow>
              <div>Tracker status pending</div>
            </PanelSectionRow>
            <PanelSectionRow>
              <div>Waiting for the first status report.</div>
            </PanelSectionRow>
          </PanelSection>
          {versionSection}
        </>
      );
    }

    const running = snapshot.unit?.running === true;
    return (
      <>
        {controls}
        <PanelSection title="Status">
          <PanelSectionRow>
            <div>
              {running
                ? "Tracker is running, but status is unavailable."
                : "Tracker status unavailable."}
            </div>
          </PanelSectionRow>
          <PanelSectionRow>
            <div>
              {running
                ? "Playtime will appear after the next valid status report."
                : "No tracker status is available right now."}
            </div>
          </PanelSectionRow>
        </PanelSection>
        {versionSection}
      </>
    );
  }

  return (
    <>
      {controls}
      <PanelSection title="Game tracking">
        {status.running.length === 0 ? (
          <PanelSectionRow>
            <div>No running game</div>
          </PanelSectionRow>
        ) : (
          status.running.map((game, index) => (
            <PanelSectionRow key={index}>
              <div>
                <div>{runningLabel(game.title)}</div>
                <div style={{ color: MUTED_COLOR }}>
                  {formatDuration(game.runtime_ms)} runtime ·{" "}
                  {formatDuration(game.active_ms)} active ·{" "}
                  {formatDuration(game.idle_ms)} idle
                </div>
              </div>
            </PanelSectionRow>
          ))
        )}
      </PanelSection>

      <PanelSection title="Playtime">
        <PanelSectionRow>
          <div>Today: {formatDuration(status.played_today_ms)}</div>
        </PanelSectionRow>
        <PanelSectionRow>
          <div>{formatRecent(status.played_recent_ms, status.recent_days)}</div>
        </PanelSectionRow>
        {status.key_waits && (
          <PanelSectionRow>
            <div style={{ color: WARNING_COLOR }}>
              Vaultime is waiting for the keyring — play is counted but
              nothing is shared until you open Vaultime in Desktop Mode.
            </div>
          </PanelSectionRow>
        )}
      </PanelSection>

      {versionSection}
    </>
  );
}

export default VaultimeStatsPanel;