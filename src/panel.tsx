// The live-stats QAM panel (Piece 9): RENDERS what the backend sends and
// computes NOTHING (hard rule) — no aggregation, no detection, no time
// math beyond formatting ms into "Xh Ym" (src/format.ts). Vaultime's
// numbers are shown as they come; never invent a number, never guess a
// game (null title -> "Hidden game"). The Start/stop CONTROLS (Piece
// 10, src/controls.tsx) are composed ABOVE this stats render — the
// stats themselves are unchanged from Piece 9.
//
// Data flow (state_hub.py): one ``vaultime_get_state`` fetch on mount,
// then BOTH events keep the snapshot live — ``vaultime_status_changed``
// updates the status slice only; ``vaultime_state_changed`` replaces the
// whole snapshot. All transport goes through src/backend.ts (the one
// file Piece 12's live-Deck check touches).

import { useCallback, useEffect, useState } from "react";
import { PanelSection, PanelSectionRow } from "@decky/ui";

import { getState, onStateChanged, onStatusChanged } from "./backend";
import VaultimeControls from "./controls";
import { trackerStatusState } from "./faults";
import { formatDuration, formatRecent, runningLabel } from "./format";
import type { StateSnapshot } from "./types";

// @decky/ui offers no alert/warning primitive (checked dist/components:
// PanelSection/Field/Item/... — no alert), so the keyring notice is a
// plainly styled warning line.
const WARNING_COLOR = "#f0ad4e";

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

  // Piece 10: the controls render FIRST in the QAM, above the stats —
  // the stats render below is unchanged from Piece 9. While the
  // snapshot is null the controls render nothing (the loading line is
  // the honest state).
  const controls = <VaultimeControls snapshot={snapshot} onChanged={refetch} />;

  // Before the first answer: a calm loading line (or the failure line —
  // both honest, neither a placeholder number).
  if (snapshot === null) {
    return (
      <>
        {controls}
        <PanelSection>
          <PanelSectionRow>
            <div>
              {loadFailed
                ? "Vaultime status could not be loaded."
                : "Loading Vaultime status…"}
            </div>
          </PanelSectionRow>
        </PanelSection>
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
          <PanelSection>
            <PanelSectionRow>
              <div>Vaultime is not running</div>
            </PanelSectionRow>
            <PanelSectionRow>
              <div>No tracker running right now.</div>
            </PanelSectionRow>
          </PanelSection>
        </>
      );
    }

    if (statusState === "pending") {
      return (
        <>
          {controls}
          <PanelSection>
            <PanelSectionRow>
              <div>Vaultime status is not available yet.</div>
            </PanelSectionRow>
            <PanelSectionRow>
              <div>Waiting for the first tracker status report.</div>
            </PanelSectionRow>
          </PanelSection>
        </>
      );
    }

    const running = snapshot.unit?.running === true;
    return (
      <>
        {controls}
        <PanelSection>
          <PanelSectionRow>
            <div>
              {running
                ? "Vaultime is running, but its status is unavailable."
                : "Vaultime status is unavailable."}
            </div>
          </PanelSectionRow>
          <PanelSectionRow>
            <div>
              {running
                ? "Playtime cannot be shown until a valid tracker status arrives."
                : "No tracker status is available right now."}
            </div>
          </PanelSectionRow>
        </PanelSection>
      </>
    );
  }

  return (
    <>
      {controls}
      <PanelSection>
        <PanelSectionRow>
          <div>Vaultime {status.version}</div>
        </PanelSectionRow>

        {status.running.length === 0 ? (
          <PanelSectionRow>
            <div>Nothing running right now.</div>
          </PanelSectionRow>
        ) : (
          status.running.map((game, index) => (
            <PanelSectionRow key={index}>
              <div>
                {runningLabel(game.title)} —{" "}
                {formatDuration(game.runtime_ms)} runtime,{" "}
                {formatDuration(game.active_ms)} active,{" "}
                {formatDuration(game.idle_ms)} idle
              </div>
            </PanelSectionRow>
          ))
        )}

        <PanelSectionRow>
          <div>Played today: {formatDuration(status.played_today_ms)}</div>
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
    </>
  );
}

export default VaultimeStatsPanel;