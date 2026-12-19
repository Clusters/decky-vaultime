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
// @decky/ui Button surface — verified against the .d.ts, not guessed:
// node_modules/@decky/ui/dist/components/Button.d.ts:3-5 declares
// ButtonProps (extends DialogButtonProps) and `Button: FC<ButtonProps>`,
// re-exported through components/index.d.ts:1 and dist/index.d.ts:3;
// Dialog.d.ts:8-12 (DialogButtonProps extends DialogCommonProps,
// Dialog.d.ts:3-7) gives children?: ReactNode, disabled?: boolean and
// onClick?(e: MouseEvent): void — exactly the three props used here.
// PIECE 12: verify live — the VISUAL layout of the button row on a
// real Deck (the prop surface itself is settled by the .d.ts above).

import { useRef, useState } from "react";
import { Button, PanelSection, PanelSectionRow } from "@decky/ui";

import { callStart, callStop } from "./backend";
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

  return (
    <>
      <PanelSection>
        <PanelSectionRow>
          {/* PIECE 12: verify live — the button-row layout on a real
              Deck (the Button props themselves are settled above). */}
          <div style={{ display: "flex", gap: "0.5rem" }}>
            <Button
              disabled={busy || startReason !== null}
              onClick={() => run(() => callStart())}
            >
              {label("Start Vaultime")}
            </Button>
            <Button
              disabled={busy || stopReason !== null}
              onClick={() => run(() => callStop())}
            >
              {label("Stop Vaultime")}
            </Button>
          </div>
        </PanelSectionRow>

        {startReason !== null && (
          <PanelSectionRow>
            <div style={{ color: MUTED_COLOR }}>{startReason}</div>
          </PanelSectionRow>
        )}
        {stopReason !== null && (
          <PanelSectionRow>
            <div style={{ color: MUTED_COLOR }}>{stopReason}</div>
          </PanelSectionRow>
        )}
        {unit?.adopted === true && (
          <PanelSectionRow>
            <div style={{ color: MUTED_COLOR }}>
              Tracking a Vaultime that was already running.
            </div>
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