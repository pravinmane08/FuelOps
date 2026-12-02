const TRANSACTION_KEY = "fuelops.oidc.pkce.transaction.v1";
const TRANSACTION_TTL_MS = 5 * 60_000;
const MAX_CLOCK_SKEW_MS = 30_000;
const BASE64URL_32 = /^[A-Za-z0-9_-]{43}$/;
const SESSION_ID = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/;
const CALLBACK_PARAMETERS = new Set([
  "code", "state", "error", "error_description", "error_uri", "iss", "session_state",
]);

function failure(code) {
  const error = new Error(code);
  error.code = code;
  return error;
}

function validText(value, maxLength) {
  return typeof value === "string" && value.length > 0 && value.length <= maxLength &&
    value.trim() === value && !/[\u0000-\u0020\u007f]/.test(value);
}

function validateIssuer(value) {
  if (!validText(value, 2048)) throw new TypeError("invalid_oidc_issuer");
  let parsed;
  try { parsed = new URL(value); } catch { throw new TypeError("invalid_oidc_issuer"); }
  if (parsed.protocol !== "https:" || !parsed.hostname || parsed.username || parsed.password ||
      parsed.search || parsed.hash) {
    throw new TypeError("invalid_oidc_issuer");
  }
  return value;
}

function validateRedirectUri(value) {
  if (!validText(value, 2048)) throw new TypeError("invalid_oidc_redirect_uri");
  let parsed;
  try { parsed = new URL(value); } catch { throw new TypeError("invalid_oidc_redirect_uri"); }
  const customScheme = /^[a-z][a-z0-9+.-]*:$/.test(parsed.protocol) &&
    !new Set(["http:", "https:", "ftp:", "file:", "data:", "javascript:", "blob:"]).has(parsed.protocol);
  if ((!customScheme && parsed.protocol !== "https:") || !parsed.hostname ||
      parsed.username || parsed.password || parsed.search || parsed.hash ||
      (parsed.protocol === "https:" && parsed.port && parsed.port !== "443")) {
    throw new TypeError("invalid_oidc_redirect_uri");
  }
  return {
    protocol: parsed.protocol,
    hostname: parsed.hostname.toLowerCase(),
    port: parsed.port,
    pathname: parsed.pathname || "/",
  };
}

function sameRedirect(callback, expected) {
  return callback.protocol === expected.protocol &&
    callback.hostname.toLowerCase() === expected.hostname &&
    callback.port === expected.port &&
    (callback.pathname || "/") === expected.pathname &&
    !callback.username && !callback.password && !callback.hash;
}

function safeEqual(left, right) {
  if (typeof left !== "string" || typeof right !== "string" || left.length !== right.length) {
    return false;
  }
  let difference = 0;
  for (let index = 0; index < left.length; index++) {
    difference |= left.charCodeAt(index) ^ right.charCodeAt(index);
  }
  return difference === 0;
}

function parseTransaction(raw, config) {
  if (typeof raw !== "string" || raw.length > 4096) return null;
  let value;
  try { value = JSON.parse(raw); } catch { return null; }
  if (!value || typeof value !== "object" || Array.isArray(value) ||
      value.version !== 1 || value.issuer !== config.issuer ||
      value.clientId !== config.clientId || value.redirectUri !== config.redirectUri ||
      value.requireIssuerResponseParameter !== config.requireIssuerResponseParameter ||
      !BASE64URL_32.test(value.state) || !BASE64URL_32.test(value.nonce) ||
      !BASE64URL_32.test(value.codeVerifier) ||
      !Number.isSafeInteger(value.createdAtMs) || value.createdAtMs <= 0) {
    return null;
  }
  return value;
}

function parseCallback(callbackUrl, redirect) {
  if (typeof callbackUrl !== "string" || callbackUrl.length > 8192) {
    throw failure("oidc_invalid_callback");
  }
  let parsed;
  try { parsed = new URL(callbackUrl); } catch { throw failure("oidc_invalid_callback"); }
  if (!sameRedirect(parsed, redirect)) throw failure("oidc_redirect_mismatch");

  const parameters = new Map();
  for (const [key, value] of parsed.searchParams.entries()) {
    if (!CALLBACK_PARAMETERS.has(key) || parameters.has(key)) {
      throw failure("oidc_invalid_callback");
    }
    parameters.set(key, value);
  }
  return parameters;
}

function normalizeSession(value, now) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const { sessionId, accessToken, expiresAtMs } = value;
  if (typeof sessionId !== "string" || !SESSION_ID.test(sessionId) ||
      !validText(accessToken, 8192) || /^Bearer\s/i.test(accessToken) ||
      !Number.isSafeInteger(expiresAtMs) || expiresAtMs <= now) {
    return null;
  }
  return Object.freeze({ sessionId, accessToken, expiresAtMs });
}

/**
 * Provider-neutral native authorization-code + PKCE transaction boundary.
 * Cryptography, secure storage, browser presentation and token exchange are
 * injected native dependencies. This module never performs network I/O.
 */
export function createOidcPkceBootstrap({
  issuer,
  clientId,
  redirectUri,
  secureStore,
  randomBase64Url,
  sha256Base64Url,
  exchangeAuthorizationCode,
  requireIssuerResponseParameter = false,
  now = Date.now,
} = {}) {
  issuer = validateIssuer(issuer);
  if (!validText(clientId, 256)) throw new TypeError("invalid_oidc_client_id");
  const redirect = validateRedirectUri(redirectUri);
  if (!secureStore || typeof secureStore.getItem !== "function" ||
      typeof secureStore.setItem !== "function" || typeof secureStore.deleteItem !== "function" ||
      typeof randomBase64Url !== "function" || typeof sha256Base64Url !== "function" ||
      typeof exchangeAuthorizationCode !== "function" || typeof now !== "function" ||
      typeof requireIssuerResponseParameter !== "boolean") {
    throw new TypeError("invalid_oidc_pkce_dependencies");
  }

  const config = { issuer, clientId, redirectUri, requireIssuerResponseParameter };
  let busy = false;
  let disposed = false;
  let activeExchangeController = null;

  function readClock() {
    const value = now();
    if (!Number.isSafeInteger(value) || value <= 0) throw failure("oidc_clock_unavailable");
    return value;
  }

  async function beginAuthorization() {
    if (disposed) throw failure("oidc_pkce_disposed");
    if (busy) throw failure("oidc_pkce_busy");
    busy = true;
    try {
      const currentTime = readClock();
      let existingRaw;
      try { existingRaw = await secureStore.getItem(TRANSACTION_KEY); }
      catch { throw failure("oidc_secure_store_unavailable"); }
      if (existingRaw !== null && existingRaw !== undefined) {
        const existing = parseTransaction(existingRaw, config);
        if (existing && existing.createdAtMs <= currentTime + MAX_CLOCK_SKEW_MS &&
            currentTime - existing.createdAtMs <= TRANSACTION_TTL_MS) {
          throw failure("oidc_authorization_in_progress");
        }
        try { await secureStore.deleteItem(TRANSACTION_KEY); }
        catch { throw failure("oidc_secure_store_unavailable"); }
      }

      let state;
      let nonce;
      let codeVerifier;
      let codeChallenge;
      try {
        state = await randomBase64Url();
        nonce = await randomBase64Url();
        codeVerifier = await randomBase64Url();
        if (![state, nonce, codeVerifier].every(value =>
          typeof value === "string" && BASE64URL_32.test(value)) ||
          new Set([state, nonce, codeVerifier]).size !== 3) {
          throw new Error("invalid_random_material");
        }
        codeChallenge = await sha256Base64Url(codeVerifier);
        if (typeof codeChallenge !== "string" || !BASE64URL_32.test(codeChallenge)) {
          throw new Error("invalid_challenge");
        }
      } catch {
        throw failure("oidc_crypto_unavailable");
      }

      if (disposed) throw failure("oidc_pkce_disposed");
      const transaction = {
        version: 1, ...config, state, nonce, codeVerifier, createdAtMs: currentTime,
      };
      try { await secureStore.setItem(TRANSACTION_KEY, JSON.stringify(transaction)); }
      catch {
        try { await secureStore.deleteItem(TRANSACTION_KEY); } catch { /* fail closed */ }
        throw failure("oidc_secure_store_unavailable");
      }
      if (disposed) {
        try { await secureStore.deleteItem(TRANSACTION_KEY); }
        catch { throw failure("oidc_secure_store_unavailable"); }
        throw failure("oidc_pkce_disposed");
      }

      return Object.freeze({
        issuer,
        clientId,
        redirectUri,
        responseType: "code",
        scope: "openid profile",
        state,
        nonce,
        codeChallenge,
        codeChallengeMethod: "S256",
      });
    } finally {
      busy = false;
    }
  }

  async function completeAuthorization(callbackUrl) {
    if (disposed) throw failure("oidc_pkce_disposed");
    if (busy) throw failure("oidc_pkce_busy");
    busy = true;
    try {
      let raw;
      try { raw = await secureStore.getItem(TRANSACTION_KEY); }
      catch { throw failure("oidc_secure_store_unavailable"); }
      if (disposed) throw failure("oidc_pkce_disposed");
      const transaction = parseTransaction(raw, config);
      if (!transaction) {
        if (raw !== null && raw !== undefined) {
          try { await secureStore.deleteItem(TRANSACTION_KEY); }
          catch { throw failure("oidc_secure_store_unavailable"); }
        }
        throw failure("oidc_no_pending_authorization");
      }

      const currentTime = readClock();
      if (transaction.createdAtMs > currentTime + MAX_CLOCK_SKEW_MS ||
          currentTime - transaction.createdAtMs > TRANSACTION_TTL_MS) {
        try { await secureStore.deleteItem(TRANSACTION_KEY); }
        catch { throw failure("oidc_secure_store_unavailable"); }
        throw failure("oidc_authorization_expired");
      }

      const parameters = parseCallback(callbackUrl, redirect);
      const callbackState = parameters.get("state");
      if (!safeEqual(callbackState, transaction.state)) {
        throw failure("oidc_state_mismatch");
      }
      const callbackIssuer = parameters.get("iss");
      if ((requireIssuerResponseParameter && callbackIssuer === undefined) ||
          (callbackIssuer !== undefined && callbackIssuer !== issuer)) {
        throw failure("oidc_issuer_mismatch");
      }

      const code = parameters.get("code");
      const providerError = parameters.get("error");
      if ((code === undefined) === (providerError === undefined) ||
          (providerError !== undefined && !/^[\x21-\x7e]{1,256}$/.test(providerError)) ||
          (code !== undefined && (!/^[\x21-\x7e]{1,4096}$/.test(code) ||
            parameters.has("error_description") || parameters.has("error_uri")))) {
        throw failure("oidc_invalid_callback");
      }

      // Consume the state/verifier before exchange so callbacks cannot replay.
      if (disposed) throw failure("oidc_pkce_disposed");
      try { await secureStore.deleteItem(TRANSACTION_KEY); }
      catch { throw failure("oidc_secure_store_unavailable"); }
      if (disposed) throw failure("oidc_pkce_disposed");
      if (providerError !== undefined) throw failure("oidc_authorization_denied");

      const controller = new AbortController();
      activeExchangeController = controller;
      let result;
      try {
        result = await exchangeAuthorizationCode({
          issuer, clientId, redirectUri, code,
          codeVerifier: transaction.codeVerifier,
          nonce: transaction.nonce,
          signal: controller.signal,
        });
      } catch {
        if (disposed || controller.signal.aborted) throw failure("oidc_pkce_disposed");
        throw failure("oidc_code_exchange_failed");
      } finally {
        if (activeExchangeController === controller) activeExchangeController = null;
      }
      if (disposed) throw failure("oidc_pkce_disposed");
      if (!result || result.verifiedIssuer !== issuer ||
          result.verifiedAudience !== clientId || result.nonceVerified !== true) {
        throw failure("oidc_identity_not_verified");
      }
      const session = normalizeSession(result.session, readClock());
      if (!session) throw failure("oidc_invalid_verified_session");
      return session;
    } finally {
      busy = false;
    }
  }

  async function cancelAuthorization() {
    if (busy) throw failure("oidc_pkce_busy");
    try { await secureStore.deleteItem(TRANSACTION_KEY); }
    catch { throw failure("oidc_secure_store_unavailable"); }
  }

  async function dispose() {
    disposed = true;
    if (activeExchangeController) activeExchangeController.abort();
    try { await secureStore.deleteItem(TRANSACTION_KEY); }
    catch { throw failure("oidc_secure_store_unavailable"); }
  }

  return Object.freeze({
    beginAuthorization,
    completeAuthorization,
    cancelAuthorization,
    dispose,
  });
}