import { createMobileDashboardReadClient } from "./dashboard-read-client.mjs";

let activeRegistration = null;
const listeners = new Set();
const connectivityListeners = new Set();

function abortError() {
  const error = new Error("mobile_dashboard_session_ended");
  error.name = "AbortError";
  return error;
}

function normalizeConnectivity(snapshot) {
  if (snapshot === true) return "online";
  if (snapshot === false) return "offline";
  if (!snapshot || typeof snapshot !== "object") return "unknown";
  if (snapshot.isConnected === false || snapshot.isInternetReachable === false) return "offline";
  if (snapshot.isConnected === true && snapshot.isInternetReachable === true) return "online";
  return "unknown";
}

function notify() {
  for (const listener of listeners) {
    try { listener(); } catch { /* Observers cannot break session teardown. */ }
  }
}

function notifyConnectivity() {
  for (const listener of connectivityListeners) {
    try { listener(getMobileDashboardConnectivity()); } catch { /* Observers cannot break reads. */ }
  }
}

function retire(registration) {
  if (registration.disposed) return;
  registration.disposed = true;
  for (const controller of registration.controllers) controller.abort();
  registration.controllers.clear();
  if (typeof registration.stopConnectivity === "function") {
    try { registration.stopConnectivity(); } catch { /* Teardown remains best-effort. */ }
  }
  registration.stopConnectivity = null;
  if (typeof registration.disposeAuthProvider === "function") {
    try { registration.disposeAuthProvider(); } catch { /* Session teardown remains fail-closed. */ }
  }
  registration.disposeAuthProvider = null;
  registration.connectivity = "unknown";
}

function invoke(registration, method, station, product, options) {
  const externalSignal = method === "readBalance" ? options : options && options.signal;
  if (registration.disposed || activeRegistration !== registration ||
      registration.connectivity === "offline") {
    return Promise.reject(abortError());
  }

  const controller = new AbortController();
  const forwardAbort = () => controller.abort();
  if (externalSignal) {
    if (externalSignal.aborted) controller.abort();
    else if (typeof externalSignal.addEventListener === "function") {
      externalSignal.addEventListener("abort", forwardAbort, { once: true });
    }
  }
  registration.controllers.add(controller);

  return Promise.resolve().then(() => {
    if (controller.signal.aborted || registration.disposed ||
        activeRegistration !== registration || registration.connectivity === "offline") {
      throw abortError();
    }
    if (method === "readBalance") {
      return registration.client.readBalance(station, product, controller.signal);
    }
    const readOptions = options && typeof options === "object" ? options : {};
    return registration.client[method](station, product, {
      ...readOptions,
      signal: controller.signal,
    });
  }).finally(() => {
    registration.controllers.delete(controller);
    if (externalSignal && typeof externalSignal.removeEventListener === "function") {
      externalSignal.removeEventListener("abort", forwardAbort);
    }
  });
}

function managedClient(registration) {
  return Object.freeze({
    readBalance(station, product, signal) {
      return invoke(registration, "readBalance", station, product, signal);
    },
    readMovements(station, product, options = {}) {
      return invoke(registration, "readMovements", station, product, options);
    },
    readShifts(station, product, options = {}) {
      return invoke(registration, "readShifts", station, product, options);
    },
  });
}

/**
 * Install the native app's trusted auth/session provider.
 *
 * Optional subscribeConnectivity receives native reachability snapshots and
 * must return an unsubscribe function. Offline transitions abort every read;
 * an online transition permits fresh reads but never replays a command.
 */
export function configureMobileDashboard(options) {
  const { subscribeConnectivity, ...clientOptions } = options || {};
  if (subscribeConnectivity !== undefined && typeof subscribeConnectivity !== "function") {
    throw new TypeError("invalid_connectivity_provider");
  }
  const client = createMobileDashboardReadClient(clientOptions);
  if (activeRegistration) retire(activeRegistration);
  const tokenProvider = clientOptions.getAccessToken;
  const disposeAuthProvider = tokenProvider && typeof tokenProvider.dispose === "function"
    ? () => tokenProvider.dispose()
    : null;

  const registration = {
    client,
    disposeAuthProvider,
    controllers: new Set(),
    disposed: false,
    connectivity: "unknown",
    stopConnectivity: null,
  };
  registration.managedClient = managedClient(registration);
  activeRegistration = registration;
  notify();
  notifyConnectivity();

  if (subscribeConnectivity) {
    try {
      const stop = subscribeConnectivity((snapshot) => {
        if (registration.disposed || activeRegistration !== registration) return;
        const next = normalizeConnectivity(snapshot);
        if (next === registration.connectivity) return;
        registration.connectivity = next;
        if (next === "offline") {
          for (const controller of registration.controllers) controller.abort();
        }
        notifyConnectivity();
      });
      if (typeof stop !== "function") throw new TypeError("invalid_connectivity_unsubscribe");
      registration.stopConnectivity = stop;
    } catch {
      retire(registration);
      activeRegistration = null;
      notify();
      notifyConnectivity();
      throw new TypeError("invalid_connectivity_subscription");
    }
  }

  return function disposeMobileDashboard() {
    if (activeRegistration !== registration) return;
    retire(registration);
    activeRegistration = null;
    notify();
    notifyConnectivity();
  };
}

export function getMobileDashboardClient() {
  return activeRegistration && !activeRegistration.disposed
    ? activeRegistration.managedClient
    : null;
}

export function getMobileDashboardConnectivity() {
  return activeRegistration && !activeRegistration.disposed
    ? activeRegistration.connectivity
    : "unknown";
}

export function subscribeMobileDashboard(listener) {
  if (typeof listener !== "function") throw new TypeError("invalid_mobile_dashboard_listener");
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function subscribeMobileConnectivity(listener) {
  if (typeof listener !== "function") throw new TypeError("invalid_mobile_connectivity_listener");
  connectivityListeners.add(listener);
  try { listener(getMobileDashboardConnectivity()); } catch { /* Observer errors are isolated. */ }
  return () => connectivityListeners.delete(listener);
}
