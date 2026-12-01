import { createMobileDashboardReadClient } from "./dashboard-read-client.mjs";

let activeRegistration = null;
const listeners = new Set();

function abortError() {
  const error = new Error("mobile_dashboard_session_ended");
  error.name = "AbortError";
  return error;
}

function notify() {
  for (const listener of listeners) {
    try { listener(); } catch { /* Observers cannot break session teardown. */ }
  }
}

function retire(registration) {
  if (registration.disposed) return;
  registration.disposed = true;
  for (const controller of registration.controllers) controller.abort();
  registration.controllers.clear();
}

function invoke(registration, method, station, product, options) {
  const externalSignal = method === "readBalance" ? options : options && options.signal;
  if (registration.disposed || activeRegistration !== registration) {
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
        activeRegistration !== registration) throw abortError();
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
 * Replacing or disposing a registration revokes its read client and aborts
 * every in-flight request. No access token is retained by this runtime.
 */
export function configureMobileDashboard(options) {
  const client = createMobileDashboardReadClient(options);
  if (activeRegistration) retire(activeRegistration);

  const registration = {
    client,
    controllers: new Set(),
    disposed: false,
  };
  registration.managedClient = managedClient(registration);
  activeRegistration = registration;
  notify();

  return function disposeMobileDashboard() {
    if (activeRegistration !== registration) return;
    retire(registration);
    activeRegistration = null;
    notify();
  };
}

export function getMobileDashboardClient() {
  return activeRegistration && !activeRegistration.disposed
    ? activeRegistration.managedClient
    : null;
}

export function subscribeMobileDashboard(listener) {
  if (typeof listener !== "function") throw new TypeError("invalid_mobile_dashboard_listener");
  listeners.add(listener);
  return () => listeners.delete(listener);
}
