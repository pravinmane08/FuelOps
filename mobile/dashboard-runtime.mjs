import { createMobileDashboardReadClient } from "./dashboard-read-client.mjs";

let activeRegistration = null;

/**
 * Install the native app's trusted auth/session provider.
 *
 * Call this from the native authentication bootstrap after sign-in. The
 * runtime stores only the client and provider callback, never an access token.
 */
export function configureMobileDashboard(options) {
  const client = createMobileDashboardReadClient(options);
  const registration = Object.freeze({ client });
  activeRegistration = registration;

  return function disposeMobileDashboard() {
    if (activeRegistration === registration) activeRegistration = null;
  };
}

export function getMobileDashboardClient() {
  return activeRegistration ? activeRegistration.client : null;
}
