// The controls + fault section (Piece 10): Start/Stop buttons and the
// human fault lines — all DERIVED ONLY from the snapshot slices via
// src/faults.ts (the frontend computes NOTHING about the world: no
// invented numbers, no guessed games, no re-diagnosis — hard rule).
//
// Data flow: the parent (src/panel.tsx) holds the snapshot and passes
// onChanged() — a re-fetch of vaultime_get_state. After a start/stop
// RPC COMPLETES the controls call onChanged() too, so the buttons flip
// even before the event lands (the events keep the parent's snapshot
// live regardless). Every RPC goes through src/backend.ts — the ONE
// seam.
//
// @decky/ui button/focus surface — verified against the .d.ts, not guessed:
// Dialog.d.ts:8-22 declares the native primary/secondary button props
// (children, disabled, onClick, and focus-related options), and
// Focusable.d.ts:3-12 declares the flow-children navigation prop.
// PIECE 12: verify live — the visual treatment and Right/Left navigation
// on a real Deck.

import { useRef, useState } from "react";
import {
  DialogButtonPrimary,
  DialogButtonSecondary,
  Focusable,
  PanelSection,
  PanelSectionRow,
  ToggleField,
} from "@decky/ui";

import { callSetAutostart, callStart, callStop } from "./backend";
import {
  preflightLines,
  setupChecklist,
  startDisabledReason,
  stopDisabledReason,
  visibleFault,
} from "./faults";
import type { StateSnapshot, SupervisorCallResult } from "./types";

// Piece 9's warning styling (panel.tsx's WARNING_COLOR — @decky/ui
// offers no alert/warning primitive, Piece 9 checked dist/components);
// MUTED_COLOR is this file's secondary-text tone.
const WARNING_COLOR = "#f0ad4e";
const MUTED_COLOR = "#8e8e93";
const RUNNING_COLOR = "#5dd39e";
const STOPPED_COLOR = "#f28b82";

interface VaultimeControlsProps {
  /** The WHOLE snapshot (null = still loading; the internal_error
   * shape {"detail": ...} carries NO slices — handled below). */
  snapshot: StateSnapshot | null;
  /** Re-fetches the snapshot (the parent's vaultime_get_state call). */
  onChanged: () => void;
}

function VaultimeControls({ snapshot, onChanged }: VaultimeControlsProps) {
  // True while a start/stop RPC is in flight: both buttons disabled,
  // both labelled "…". busyRef is the SYNCHRONOUS double-press guard
  // (state flips a render late); busy drives the label/disabled.
  const busyRef = useRef(false);
  const [busy, setBusy] = useState(false);
  // Keep the RPC's own outcome: spawn failures and hub internal errors
  // may not be present in unit.last_exit in the next snapshot.
  const [callResult, setCallResult] = useState<SupervisorCallResult | null>(null);
  const [settingError, setSettingError] = useState<string | null>(null);

  // The internal_error shape ({"detail": ...} — state_hub.call_get_state's
  // never-raise fallback) carries NO slices at all: one calm line, and
  // NEVER a crash (defensive access everywhere below).
  const partial = snapshot as Partial<StateSnapshot> | null;
  if (
    partial !== null &&
    (partial.unit === undefined || partial.setup === undefined)
  ) {
    return (
      <PanelSection>
        <PanelSectionRow>
          <div style={{ color: MUTED_COLOR }}>Backend error.</div>
        </PanelSectionRow>
      </PanelSection>
    );
  }

  if (snapshot === null) {
    // Still loading — the parent's loading line is the honest state;
    // the controls claim nothing they have not been told.
    return null;
  }

  const run = (rpc: () => Promise<SupervisorCallResult>) => {
    if (busyRef.current) {
      return; // guard double-presses (the buttons are disabled too)
    }
    busyRef.current = true;
    setBusy(true);
    setCallResult(null);
    rpc()
      .then((result) => {
        // Use the returned outcome immediately; the refetch may still
        // contain an older unit.last_exit (or none at all).
        setCallResult(result);
        // Flip the buttons even before the event lands.
        onChanged();
      })
      .catch(() => {
        // A rejection here is transport-level (the backend callables
        // never raise for contract-level outcomes — state_hub.py);
        // stay calm — the events may still deliver the truth.
      })
      .finally(() => {
        busyRef.current = false;
        setBusy(false);
      });
  };

  const updateAutostart = (checked: boolean) => {
    if (busyRef.current) {
      return;
    }
    busyRef.current = true;
    setBusy(true);
    setCallResult(null);
    setSettingError(null);
    callSetAutostart(checked)
      .then((result) => {
        if (!result.ok) {
          setSettingError(result.detail ?? "Could not save the autostart setting.");
        }
        onChanged();
      })
      .catch(() => {
        setSettingError("Could not save the autostart setting.");
      })
      .finally(() => {
        busyRef.current = false;
        setBusy(false);
      });
  };

  const unit = snapshot.unit;
  const setup = snapshot.setup;

  const startReason = startDisabledReason(snapshot);
  const stopReason = stopDisabledReason(snapshot);
  const faultView = visibleFault(snapshot, callResult);
  const advice = faultView.advice;
  const fault = faultView.message;
  // The backend's detail (which already carries supervisor's journal
  // hint — never duplicated, hard rule) shows as a secondary line —
  // but only when there is a fault line and the detail adds something
  // the line does not already say.
  const faultDetail = faultView.detail;
  const showDetail =
    fault !== "" && faultDetail !== "" && faultDetail !== fault;
  const checklist = setupChecklist(setup);
  const warnings = preflightLines(snapshot.preflight ?? null);
  const label = (text: string) => (busy ? "…" : text);
  const trackingRunning = unit?.running === true;
  const startReasonDetail =
    startReason === "Already counting." ? null : startReason;
  const stopReasonDetail =
    stopReason === "Nothing is running." ? null : stopReason;

  return (
    <>
      <PanelSection>
        <PanelSectionRow>
          <div>
            Vaultime tracking{" "}
            <span style={{ color: trackingRunning ? RUNNING_COLOR : STOPPED_COLOR }}>
              {trackingRunning ? "running" : "stopped"}
            </span>
          </div>
        </PanelSectionRow>

        <PanelSectionRow>
          {/* Keep the native Decky button treatment, but make the gamepad
              navigation explicitly horizontal so Right/Left moves between
              the two actions instead of falling back to vertical flow. */}
          <Focusable
            flow-children="row"
            style={{ display: "flex", gap: "0.5rem", width: "100%" }}
          >
            <DialogButtonPrimary
              disabled={busy || startReason !== null}
              onClick={() => run(() => callStart())}
              style={{
                flex: "1 1 0",
                minWidth: 0,
                padding: "10px 8px",
                whiteSpace: "nowrap",
              }}
            >
              {label("Start")}
            </DialogButtonPrimary>
            <DialogButtonSecondary
              disabled={busy || stopReason !== null}
              onClick={() => run(() => callStop())}
              style={{
                flex: "1 1 0",
                minWidth: 0,
                padding: "10px 8px",
                whiteSpace: "nowrap",
              }}
            >
              {label("Stop")}
            </DialogButtonSecondary>
          </Focusable>
        </PanelSectionRow>

        {startReasonDetail !== null && (
          <PanelSectionRow>
            <div style={{ color: MUTED_COLOR }}>{startReasonDetail}</div>
          </PanelSectionRow>
        )}
        {stopReasonDetail !== null && (
          <PanelSectionRow>
            <div style={{ color: MUTED_COLOR }}>{stopReasonDetail}</div>
          </PanelSectionRow>
        )}
        {unit?.adopted === true && (
          <PanelSectionRow>
            <div style={{ color: MUTED_COLOR }}>
              Tracking a Vaultime that was already running.
            </div>
          </PanelSectionRow>
        )}

        <PanelSectionRow>
          <ToggleField
            label="Autostart on Game Mode"
            checked={snapshot.settings?.autostart === true}
            disabled={busy}
            onChange={updateAutostart}
          />
        </PanelSectionRow>

        {(snapshot.settings?.state_read_only === true ||
          snapshot.settings?.state_error) && (
          <PanelSectionRow>
            <div style={{ color: WARNING_COLOR }}>
              Plugin settings could not be saved
              {snapshot.settings?.state_error
                ? `: ${snapshot.settings.state_error}`
                : "."}{" "}
              Fix the state file in Desktop Mode and restart Decky.
            </div>
          </PanelSectionRow>
        )}

        {settingError !== null && (
          <PanelSectionRow>
            <div style={{ color: WARNING_COLOR }}>{settingError}</div>
          </PanelSectionRow>
        )}

        {advice !== "" && (
          <PanelSectionRow>
            <div style={{ color: WARNING_COLOR }}>{advice}</div>
          </PanelSectionRow>
        )}

        {fault !== "" && (
          <PanelSectionRow>
            <div>{fault}</div>
          </PanelSectionRow>
        )}
        {showDetail && (
          <PanelSectionRow>
            <div style={{ color: MUTED_COLOR, fontSize: "0.85em" }}>
              {faultDetail}
            </div>
          </PanelSectionRow>
        )}
      </PanelSection>

      {setup?.state !== "ok" && (
        <PanelSection title="Set up Vaultime">
          {checklist.map((item, index) => (
            <PanelSectionRow key={index}>
              <div>
                {index + 1}. {item.done ? "[x]" : "[ ]"} {item.text}
              </div>
            </PanelSectionRow>
          ))}
        </PanelSection>
      )}

      {warnings.length > 0 && (
        <PanelSection>
          {warnings.map((line, index) => (
            <PanelSectionRow key={index}>
              <div style={{ color: WARNING_COLOR }}>{line}</div>
            </PanelSectionRow>
          ))}
        </PanelSection>
      )}
    </>
  );
}

export default VaultimeControls;