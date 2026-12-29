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
import { DialogButtonPrimary, PanelSection, PanelSectionRow } from "@decky/ui";
import manifest from "@decky/manifest";

import { confirmLaunchPin, getState, onStateChanged, onStatusChanged } from "./backend";
import VaultimeControls from "./controls";
import { trackerStatusState } from "./faults";
import { formatDuration, runningLabel } from "./format";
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
  // Changed-binary confirmation: the launch.json binary no longer
  // matches the hash pin, so starts are refused until the user confirms.
  const pinBanner =
    snapshot?.setup?.pin === "changed" ? (
      <PanelSection title={`Vaultime (${snapshot.setup.version ?? "?"})`}>
        <PanelSectionRow>
          <div style={{ color: WARNING_COLOR }}>
            A new version of Vaultime was found. If you updated or
            installed Vaultime in Desktop Mode, confirm it to start
            counting again.
          </div>
        </PanelSectionRow>
        <PanelSectionRow>
          {/* Native Decky/Steam primary button (same treatment as Start),
              tinted amber to match the warning. */}
          <DialogButtonPrimary
            style={{
              width: "100%",
              background: "#f0ad4e",
              color: "#171a21",
              fontWeight: 700,
            }}
            onClick={async () => {
              const res = await confirmLaunchPin().catch(() => ({ ok: false }));
              if (res.ok) getState().then(setSnapshot).catch(() => {});
            }}
          >
            {`Confirm — Vaultime ${snapshot.setup.version ?? "?"}`}
          </DialogButtonPrimary>
        </PanelSectionRow>
      </PanelSection>
    ) : null;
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

  // The internal_error shape ({"detail": ...} — call_get_state's
  // never-raise fallback) carries NO slices: show a calm error, never
  // the "pending" loading state (controls.tsx guards the same shape).
  const partial = snapshot as Partial<StateSnapshot> | null;
  if (
    partial !== null &&
    (partial.unit === undefined || partial.setup === undefined)
  ) {
    return (
      <>
        {controls}
        <PanelSection title="Status">
          <PanelSectionRow>
            <div style={{ color: MUTED_COLOR }}>Backend error.</div>
          </PanelSectionRow>
        </PanelSection>
        {versionSection}
      </>
    );
  }


  // Before the first answer: a calm loading line (or the failure line —
  // both honest, neither a placeholder number).
  if (snapshot === null) {
    return (
      <>
        {controls}
        {pinBanner}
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
        {pinBanner}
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
      {pinBanner}
      <PanelSection title="Game tracking">
        {status.running.length === 0 ? (
          <PanelSectionRow>
            <div>No running game</div>
          </PanelSectionRow>
        ) : (
          status.running.map((game, index) => {
            // Draft v2: stacked active/idle bar, runtime as the whole.
            // Purely presentational scaling of the reported ms (like
            // formatDuration) — no new numbers, no aggregation.
            const activePct =
              game.runtime_ms > 0
                ? Math.min(100, (game.active_ms / game.runtime_ms) * 100)
                : 0;
            const idlePct =
              game.runtime_ms > 0
                ? Math.min(100 - activePct, (game.idle_ms / game.runtime_ms) * 100)
                : 0;
            return (
              <PanelSectionRow key={index}>
                <div>
                  <div>{runningLabel(game.title)}</div>
                  {game.runtime_ms > 0 && (
                    <div
                      style={{
                        display: "flex",
                        height: 10,
                        background: "#33373f",
                        borderRadius: 5,
                        overflow: "hidden",
                        margin: "4px 0 2px",
                      }}
                    >
                      <div style={{ width: `${activePct}%`, background: "#3fb68b" }} />
                      <div style={{ width: `${idlePct}%`, background: "#5b6470" }} />
                    </div>
                  )}
                  <div
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      color: MUTED_COLOR,
                    }}
                  >
                    <span>{formatDuration(game.runtime_ms)} runtime</span>
                    <span>
                      {formatDuration(game.active_ms)} active ·{" "}
                      {formatDuration(game.idle_ms)} idle
                    </span>
                  </div>
                </div>
              </PanelSectionRow>
            );
          })
        )}
      </PanelSection>

      <PanelSection title="Playtime">
        {/* Draft v2: text only, in the Game Tracking row style (label
            left, muted value right). No bars: with no scale reference a
            bar would imply a comparison that does not exist. */}
        <PanelSectionRow>
          <div
            style={{ display: "flex", justifyContent: "space-between" }}
          >
            <span>Today</span>
            <span style={{ color: MUTED_COLOR }}>
              {formatDuration(status.played_today_ms)}
            </span>
          </div>
        </PanelSectionRow>
        <PanelSectionRow>
          <div
            style={{ display: "flex", justifyContent: "space-between" }}
          >
            <span>
              Last {status.recent_days}{" "}
              {status.recent_days === 1 ? "day" : "days"}
            </span>
            <span style={{ color: MUTED_COLOR }}>
              {formatDuration(status.played_recent_ms)}
            </span>
          </div>
        </PanelSectionRow>
        <PanelSectionRow>
          <div style={{ color: "#7d838c", fontSize: 12 }}>
            Today is included in the last {status.recent_days}{" "}
            {status.recent_days === 1 ? "day" : "days"}.
          </div>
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