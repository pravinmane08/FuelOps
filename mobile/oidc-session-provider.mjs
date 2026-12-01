const SESSION_ID = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;

function abortError() {
  const error = new Error("oidc_session_aborted");
  error.name = "AbortError";
  return error;
}

function unavailableError() {
  return new Error("oidc_session_unavailable");
}

function validToken(value) {
  return typeof value === "string" && value.length > 0 && value.length <= 8192 &&
    value.trim() === value && !/^Bearer\\s/i.test(value) &&
    !/[\\s\\u0000-\\u001f\\u007f]/.test(value);
}

function normalizeSession(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const { sessionId, accessToken, expiresAtMs } = value;
  if (typeof sessionId !== "string" || !SESSION_ID.test(sessionId) ||
      !validToken(accessToken) || !Number.isSafeInteger(expiresAtMs) || expiresAtMs <= 0) {
    return null;
  }
  return { sessionId, accessToken, expiresAtMs };
}

function withAbort(promise, signal) {
  if (!signal || typeof signal.addEventListener !== "function") return Promise.resolve(promise);
  if (signal.aborted) return Promise.reject(abortError());
  return new Promise((resolve, reject) => {
    let settled = false;
    const finish = (callback, value) => {
      if (settled) return;
      settled = true;
      signal.removeEventListener("abort", onAbort);
      callback(value);
    };
    const onAbort = () => finish(reject, abortError());
    signal.addEventListener("abort", onAbort, { once: true });
    if (signal.aborted) {
      onAbort();
      return;
    }
    Promise.resolve(promise).then(
      (value) => finish(resolve, value),
      (error) => finish(reject, error),
    );
  });
}

/**
 * Adapt a trusted native OIDC/session SDK to the dashboard's access-token
 * callback. The SDK, not this adapter, must verify issuer, audience, signature,
 * nonce and authorization claims before returning a session.
 *
 * Session shape: { sessionId, accessToken, expiresAtMs }. sessionId is an
 * opaque, non-PII identifier stable for one signed-in session. expiresAtMs is
 * an absolute Unix epoch timestamp in milliseconds.
 */
export function createOidcAccessTokenProvider({
  getSession,
  refreshSession,
  now = Date.now,
  minimumValidityMs = 60_000,
  refreshCooldownMs = 5_000,
} = {}) {
  if (typeof getSession !== "function" || typeof refreshSession !== "function" ||
      typeof now !== "function") {
    throw new TypeError("invalid_oidc_session_provider");
  }
  if (!Number.isSafeInteger(minimumValidityMs) ||
      minimumValidityMs < 0 || minimumValidityMs > 300_000) {
    throw new TypeError("invalid_oidc_refresh_window");
  }
  if (!Number.isSafeInteger(refreshCooldownMs) ||
      refreshCooldownMs < 0 || refreshCooldownMs > 60_000) {
    throw new TypeError("invalid_oidc_refresh_cooldown");
  }

  let disposed = false;
  let activeSessionId = null;
  let cachedSession = null;
  let inFlight = null;
  let refreshBlockedUntilMs = 0;

  function readClock() {
    const value = now();
    if (!Number.isSafeInteger(value) || value <= 0) throw unavailableError();
    return value;
  }

  function clearSession() {
    if (inFlight) inFlight.controller.abort();
    inFlight = null;
    activeSessionId = null;
    cachedSession = null;
    refreshBlockedUntilMs = 0;
  }

  function refreshFor(session) {
    if (inFlight && inFlight.sessionId === session.sessionId) return inFlight.promise;
    if (inFlight) inFlight.controller.abort();

    const controller = new AbortController();
    const entry = { sessionId: session.sessionId, controller, promise: null };
    const refreshWork = Promise.resolve().then(() =>
      refreshSession({ session, signal: controller.signal }));
    entry.promise = withAbort(refreshWork, controller.signal).then((value) => {
      if (disposed || activeSessionId !== entry.sessionId || controller.signal.aborted) {
        throw abortError();
      }
      const refreshed = normalizeSession(value);
      if (!refreshed || refreshed.sessionId !== entry.sessionId ||
          refreshed.expiresAtMs - readClock() <= minimumValidityMs) {
        throw unavailableError();
      }
      if (cachedSession && cachedSession.sessionId === entry.sessionId &&
          cachedSession.expiresAtMs > refreshed.expiresAtMs) {
        return cachedSession;
      }
      cachedSession = refreshed;
      refreshBlockedUntilMs = 0;
      return refreshed;
    }).catch((error) => {
      if (disposed || controller.signal.aborted || (error && error.name === "AbortError")) {
        throw abortError();
      }
      // Bound retries during an issuer/session outage; never expose provider details.
      try { refreshBlockedUntilMs = readClock() + refreshCooldownMs; }
      catch { refreshBlockedUntilMs = Number.MAX_SAFE_INTEGER; }
      throw unavailableError();
    }).finally(() => {
      if (inFlight === entry) inFlight = null;
    });
    inFlight = entry;
    return entry.promise;
  }

  async function getAccessToken({ signal } = {}) {
    if (disposed || (signal && signal.aborted)) throw abortError();

    let rawSession;
    try {
      rawSession = await withAbort(
        Promise.resolve().then(() => getSession({ signal })),
        signal,
      );
    } catch (error) {
      if (disposed || (signal && signal.aborted) || (error && error.name === "AbortError")) {
        throw abortError();
      }
      // A session-store outage fails closed; no previously cached token is used.
      throw unavailableError();
    }

    if (disposed || (signal && signal.aborted)) throw abortError();
    const incoming = normalizeSession(rawSession);
    if (!incoming) {
      clearSession();
      throw unavailableError();
    }

    if (activeSessionId !== incoming.sessionId) {
      if (inFlight) inFlight.controller.abort();
      inFlight = null;
      cachedSession = null;
      refreshBlockedUntilMs = 0;
      activeSessionId = incoming.sessionId;
    }
    if (!cachedSession || incoming.expiresAtMs > cachedSession.expiresAtMs) {
      cachedSession = incoming;
    }

    const current = cachedSession;
    const currentTime = readClock();
    if (current.expiresAtMs - currentTime > minimumValidityMs) {
      return current.accessToken;
    }
    if (currentTime < refreshBlockedUntilMs) throw unavailableError();

    const refreshed = await withAbort(refreshFor(current), signal);
    if (disposed || (signal && signal.aborted)) throw abortError();
    return refreshed.accessToken;
  }

  Object.defineProperty(getAccessToken, "dispose", {
    value() {
      if (disposed) return;
      disposed = true;
      clearSession();
    },
    enumerable: false,
    configurable: false,
    writable: false,
  });
  return getAccessToken;
}
