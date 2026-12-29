import { FaExclamationTriangle } from "react-icons/fa";

import {
  ackNotification,
  getNotifications,
  onNotification,
  showToast,
} from "./backend";
import type { VaultimeNotification } from "./types";

/**
 * Register the plugin-lifetime notification listener.
 *
 * This is intentionally called from definePlugin's factory, not from the QAM
 * panel component: Decky loads the plugin frontend even when the QAM is closed.
 * The backend outbox covers events emitted before this listener exists.
 */
export function registerNotifications(): () => void {
  let active = true;
  let retry: ReturnType<typeof setTimeout> | undefined;
  let retryDelay = 1000;
  let fetchInFlight = false;
  let fetchAgain = false;
  let hasFetched = false;
  const shown = new Set<string>();

  const display = async (notification: VaultimeNotification) => {
    if (!active || shown.has(notification.id)) {
      return;
    }
    shown.add(notification.id);
    try {
      showToast({
        title: notification.action_needed ? (
          <>
            <span style={{ color: "#e5484d", fontWeight: 700 }}>Action needed — </span>
            {notification.title || "Vaultime"}
          </>
        ) : (
          notification.title || "Vaultime"
        ),
        body: notification.body || "Vaultime needs your attention.",
        subtext: notification.detail || undefined,
        icon: <FaExclamationTriangle />,
        duration: 10000,
      });
    } catch {
      // If the toast itself failed, allow a later pending fetch to retry it.
      if (active) {
        shown.delete(notification.id);
      }
      return;
    }
    try {
      await ackNotification(notification.id);
    } catch {
      // Keep the ID in ``shown``: the toast was already displayed, so a retry
      // in this frontend lifetime must not display it a second time.
    }
  };

  const cancelRetry = () => {
    if (retry !== undefined) {
      clearTimeout(retry);
      retry = undefined;
    }
  };

  const scheduleRetry = () => {
    if (!active || retry !== undefined || fetchAgain) {
      return;
    }
    const delay = retryDelay;
    retryDelay = Math.min(retryDelay * 2, 30000);
    retry = setTimeout(() => {
      retry = undefined;
      void fetchPending();
    }, delay);
  };

  // The event alone is not sufficient during early boot: the backend may have
  // emitted before this plugin frontend connected. Fetch and acknowledge the
  // same outbox entries, using the ID set to close the event/fetch race.
  const fetchPending = async () => {
    if (!active) {
      return;
    }
    if (fetchInFlight) {
      // Coalesce a reconnect/event arriving while an RPC is in flight.
      fetchAgain = true;
      return;
    }

    fetchInFlight = true;
    cancelRetry();
    try {
      const notifications = await getNotifications();
      if (!active) {
        return;
      }
      if (!Array.isArray(notifications)) {
        throw new Error("Invalid notification response");
      }
      hasFetched = true;
      retryDelay = 1000;
      for (const notification of notifications) {
        void display(notification);
      }
    } catch {
      // Keep trying for the lifetime of this frontend registration. The delay
      // is capped so a long outage does not result in unbounded backoff.
      if (active && !fetchAgain) {
        scheduleRetry();
      }
    } finally {
      fetchInFlight = false;
      if (active && fetchAgain) {
        fetchAgain = false;
        cancelRetry();
        void fetchPending();
      }
    }
  };

  const listener = (notification: VaultimeNotification) => {
    if (!active) {
      return;
    }
    void display(notification);
    if (retry !== undefined || !hasFetched) {
      // A backend event also shows that its RPC connection is reachable. Use
      // it as an immediate retry instead of waiting for the next backoff.
      cancelRetry();
      void fetchPending();
    }
  };
  const stopListening = onNotification(listener);

  void fetchPending();

  return () => {
    active = false;
    cancelRetry();
    fetchAgain = false;
    shown.clear();
    stopListening();
  };
}
