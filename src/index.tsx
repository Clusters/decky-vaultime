import { definePlugin } from "@decky/api";
import { FaClock } from "react-icons/fa";

import VaultimeStatsPanel from "./panel";
import { registerNotifications } from "./notifications";

// Piece 9 (Milestone C): the QAM body is the LIVE STATS panel — it only
// RENDERS what the backend sends (state_hub.py via src/backend.ts) and
// computes nothing. Start/stop CONTROLS are Piece 10.

export default definePlugin(() => {
  const stopNotifications = registerNotifications();
  return {
    // The name shown in the Quick Access Menu's plugin list
    name: "Vaultime",
    // The element displayed at the top of the plugin's menu
    titleView: <>Vaultime</>,
    // The icon displayed in the plugin list
    icon: <FaClock />,
    // The content of the plugin's menu
    content: <VaultimeStatsPanel />,
    // Decky calls this on plugin unload/reload, not merely when the QAM closes.
    onDismount: stopNotifications,
  };
});