import { validateOidcDiscoveryMetadata } from "./oidc-discovery.mjs";

const TRANSACTION_KEY = "fuelops.oidc.pkce.transaction.v1";
const KEYCHAIN_SERVICE = "com.fuelops.oidc.pkce.v1";
const MAX_TRANSACTION_CHARS = 1024;
const BASE64URL_32 = /^[A-Za-z0-9_-]{43}$/;
const BASE64_SHA256 = /^[A-Za-z0-9+/]{43}=$/;
const BASE64URL_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";

function failure(code) {
  const error = new Error(code);
  error.code = code;
  return error;
}

function isPlainRecord(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const prototype = Object.getPrototypeOf(value);
  return prototype === Object.prototype || prototype === null;
}

function safeText(value, maximum = 2048) {
  return typeof value === "string" && value.length > 0 && value.length <= maximum &&
    value.trim() === value && !/[\u0000-\u0020\u007f]/.test(value);
}

function encodeBase64Url(bytes) {
  if (!(bytes instanceof Uint8Array) || bytes.length !== 32) {
    throw failure("native_oidc_crypto_unavailable");
  }
  let encoded = "";
  for (let index = 0; index < bytes.length; index += 3) {
    const first = bytes[index];
    const hasSecond = index + 1 < bytes.length;
    const hasThird = index + 2 < bytes.length;
    const second = hasSecond ? bytes[index + 1] : 0;
    const third = hasThird ? bytes[index + 2] : 0;
    encoded += BASE64URL_ALPHABET[first >> 2];
    encoded += BASE64URL_ALPHABET[((first & 3) << 4) | (second >> 4)];
    if (hasSecond) encoded += BASE64URL_ALPHABET[((second & 15) << 2) | (third >> 6)];
    if (hasThird) encoded += BASE64URL_ALPHABET[third & 63];
  }
  if (!BASE64URL_32.test(encoded)) throw failure("native_oidc_crypto_unavailable");
  return encoded;
}

function validateRedirectUri(value) {
  if (!safeText(value)) throw failure("native_oidc_invalid_redirect");
  let parsed;
  try { parsed = new URL(value); } catch { throw failure("native_oidc_invalid_redirect"); }
  const customScheme = /^[a-z][a-z0-9+.-]*:$/.test(parsed.protocol) &&
    !new Set(["http:", "https:", "ftp:", "file:", "data:", "javascript:", "blob:"]).has(parsed.protocol);
  if ((!customScheme && parsed.protocol !== "https:") || !parsed.hostname ||
      parsed.username || parsed.password || parsed.search || parsed.hash ||
      (parsed.protocol === "https:" && parsed.port && parsed.port !== "443")) {
    throw failure("native_oidc_invalid_redirect");
  }
  return value;
}

function validateAuthorizationInput({ metadata, expectedIssuer, allowedHosts, request } = {}) {
  let discovery;
  try {
    discovery = validateOidcDiscoveryMetadata({ metadata, expectedIssuer, allowedHosts });
  } catch {
    throw failure("native_oidc_invalid_discovery");
  }
  if (!isPlainRecord(request) || request.issuer !== discovery.issuer ||
      !safeText(request.clientId, 256) || !safeText(request.redirectUri) ||
      request.responseType !== "code" || request.scope !== "openid profile" ||
      request.codeChallengeMethod !== "S256" || !BASE64URL_32.test(request.state) ||
      !BASE64URL_32.test(request.nonce) || !BASE64URL_32.test(request.codeChallenge)) {
    throw failure("native_oidc_invalid_authorization_request");
  }
  validateRedirectUri(request.redirectUri);
  return discovery;
}

export function buildNativeAuthorizationUrl(input) {
  const { authorizationEndpoint } = validateAuthorizationInput(input);
  const endpoint = new URL(authorizationEndpoint);
  const { request } = input;
  endpoint.searchParams.set("response_type", "code");
  endpoint.searchParams.set("client_id", request.clientId);
  endpoint.searchParams.set("redirect_uri", request.redirectUri);
  endpoint.searchParams.set("scope", "openid profile");
  endpoint.searchParams.set("state", request.state);
  endpoint.searchParams.set("nonce", request.nonce);
  endpoint.searchParams.set("code_challenge", request.codeChallenge);
  endpoint.searchParams.set("code_challenge_method", "S256");
  return endpoint.toString();
}

/**
 * Build native platform bindings for the provider-neutral PKCE flow.
 * Injected modules are Expo SDK modules in the app and deterministic fakes
 * in tests. Only the short-lived PKCE transaction may use this secure store.
 */
export function createNativeOidcPlatform({
  secureStoreModule,
  cryptoModule,
  webBrowserModule,
} = {}) {
  if (!secureStoreModule || typeof secureStoreModule.getItemAsync !== "function" ||
      typeof secureStoreModule.setItemAsync !== "function" ||
      typeof secureStoreModule.deleteItemAsync !== "function" ||
      !Number.isSafeInteger(secureStoreModule.WHEN_UNLOCKED_THIS_DEVICE_ONLY) ||
      !cryptoModule || typeof cryptoModule.getRandomBytesAsync !== "function" ||
      typeof cryptoModule.digestStringAsync !== "function" ||
      !cryptoModule.CryptoDigestAlgorithm || !cryptoModule.CryptoEncoding ||
      !webBrowserModule || typeof webBrowserModule.openAuthSessionAsync !== "function") {
    throw new TypeError("invalid_native_oidc_modules");
  }

  const storageOptions = Object.freeze({
    keychainService: KEYCHAIN_SERVICE,
    keychainAccessible: secureStoreModule.WHEN_UNLOCKED_THIS_DEVICE_ONLY,
    requireAuthentication: false,
  });

  function assertTransactionKey(key) {
    if (key !== TRANSACTION_KEY) throw failure("native_oidc_storage_key_rejected");
  }

  const secureStore = Object.freeze({
    async getItem(key) {
      assertTransactionKey(key);
      try {
        const value = await secureStoreModule.getItemAsync(key, storageOptions);
        if (value === null || value === undefined) return null;
        if (typeof value !== "string" || value.length > MAX_TRANSACTION_CHARS ||
            !/^[\x20-\x7e]*$/.test(value)) {
          throw failure("native_oidc_secure_store_unavailable");
        }
        return value;
      } catch {
        throw failure("native_oidc_secure_store_unavailable");
      }
    },
    async setItem(key, value) {
      assertTransactionKey(key);
      if (typeof value !== "string" || value.length > MAX_TRANSACTION_CHARS ||
          !/^[\x20-\x7e]*$/.test(value)) {
        throw failure("native_oidc_secure_store_unavailable");
      }
      try { await secureStoreModule.setItemAsync(key, value, storageOptions); }
      catch { throw failure("native_oidc_secure_store_unavailable"); }
    },
    async deleteItem(key) {
      assertTransactionKey(key);
      try { await secureStoreModule.deleteItemAsync(key, storageOptions); }
      catch { throw failure("native_oidc_secure_store_unavailable"); }
    },
  });

  async function randomBase64Url() {
    try {
      const bytes = await cryptoModule.getRandomBytesAsync(32);
      return encodeBase64Url(bytes);
    } catch {
      throw failure("native_oidc_crypto_unavailable");
    }
  }

  async function sha256Base64Url(value) {
    if (!BASE64URL_32.test(value)) throw failure("native_oidc_crypto_unavailable");
    try {
      const digest = await cryptoModule.digestStringAsync(
        cryptoModule.CryptoDigestAlgorithm.SHA256,
        value,
        { encoding: cryptoModule.CryptoEncoding.BASE64 },
      );
      if (typeof digest !== "string" || !BASE64_SHA256.test(digest)) {
        throw failure("native_oidc_crypto_unavailable");
      }
      const encoded = digest.replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
      if (!BASE64URL_32.test(encoded)) throw failure("native_oidc_crypto_unavailable");
      return encoded;
    } catch {
      throw failure("native_oidc_crypto_unavailable");
    }
  }

  async function openAuthorizationSession(input) {
    const authorizationUrl = buildNativeAuthorizationUrl(input);
    const { request } = input;
    let result;
    try {
      result = await webBrowserModule.openAuthSessionAsync(authorizationUrl, request.redirectUri);
    } catch {
      throw failure("native_oidc_authorization_session_failed");
    }
    if (result && result.type === "success" && typeof result.url === "string" &&
        result.url.length > 0 && result.url.length <= 8192) {
      return result.url;
    }
    if (result && (result.type === "cancel" || result.type === "dismiss")) {
      throw failure("native_oidc_authorization_cancelled");
    }
    throw failure("native_oidc_authorization_session_failed");
  }

  return Object.freeze({
    secureStore,
    randomBase64Url,
    sha256Base64Url,
    buildAuthorizationUrl: buildNativeAuthorizationUrl,
    openAuthorizationSession,
  });
}
