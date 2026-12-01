import test from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import {
  buildNativeAuthorizationUrl,
  createNativeOidcPlatform,
} from "./native-oidc-platform-core.mjs";

const transactionKey = "fuelops.oidc.pkce.transaction.v1";
const issuer = "https://issuer.synthetic.invalid";
const redirectUri = "fuelops://oauth/callback";
const metadata = Object.freeze({
  issuer,
  authorization_endpoint: "https://issuer.synthetic.invalid/authorize",
  token_endpoint: "https://issuer.synthetic.invalid/token",
  jwks_uri: "https://keys.synthetic.invalid/jwks",
  response_types_supported: ["code"],
  grant_types_supported: ["authorization_code"],
  token_endpoint_auth_methods_supported: ["none"],
  code_challenge_methods_supported: ["S256"],
  id_token_signing_alg_values_supported: ["RS256"],
  subject_types_supported: ["public"],
  scopes_supported: ["openid", "profile"],
  authorization_response_iss_parameter_supported: true,
});
const discoveryInput = Object.freeze({
  metadata,
  expectedIssuer: issuer,
  allowedHosts: ["issuer.synthetic.invalid", "keys.synthetic.invalid"],
});
const request = Object.freeze({
  issuer,
  clientId: "fuelops-mobile-synthetic",
  redirectUri,
  responseType: "code",
  scope: "openid profile",
  state: "A".repeat(43),
  nonce: "B".repeat(43),
  codeChallenge: "C".repeat(43),
  codeChallengeMethod: "S256",
});

function harness() {
  const values = new Map();
  const storageCalls = [];
  const browserCalls = [];
  const browserResult = {
    type: "success",
    url: redirectUri + "?code=synthetic-code&state=" + request.state + "&iss=" + encodeURIComponent(issuer),
  };
  const secureStoreModule = {
    WHEN_UNLOCKED_THIS_DEVICE_ONLY: 4,
    async getItemAsync(key, options) {
      storageCalls.push({ method: "get", key, options });
      return values.has(key) ? values.get(key) : null;
    },
    async setItemAsync(key, value, options) {
      storageCalls.push({ method: "set", key, value, options });
      values.set(key, value);
    },
    async deleteItemAsync(key, options) {
      storageCalls.push({ method: "delete", key, options });
      values.delete(key);
    },
  };
  const cryptoModule = {
    CryptoDigestAlgorithm: { SHA256: "SHA-256" },
    CryptoEncoding: { BASE64: "base64" },
    async getRandomBytesAsync(length) {
      assert.equal(length, 32);
      return Uint8Array.from({ length }, (_, index) => index);
    },
    async digestStringAsync(algorithm, value, options) {
      assert.equal(algorithm, "SHA-256");
      assert.deepEqual(options, { encoding: "base64" });
      return createHash("sha256").update(value, "utf8").digest("base64");
    },
  };
  const webBrowserModule = {
    async openAuthSessionAsync(url, redirect) {
      browserCalls.push({ url, redirect });
      return browserResult;
    },
  };
  const platform = createNativeOidcPlatform({ secureStoreModule, cryptoModule, webBrowserModule });
  return { platform, values, storageCalls, browserCalls, secureStoreModule, webBrowserModule, browserResult };
}

test("secure storage is limited to the PKCE transaction and device-only unlocked Keychain policy", async () => {
  const h = harness();
  const value = JSON.stringify({ version: 1, state: "synthetic-state" });
  await h.platform.secureStore.setItem(transactionKey, value);
  assert.equal(await h.platform.secureStore.getItem(transactionKey), value);
  await h.platform.secureStore.deleteItem(transactionKey);
  assert.equal(await h.platform.secureStore.getItem(transactionKey), null);
  assert.equal(h.storageCalls.length, 4);
  for (const call of h.storageCalls) {
    assert.equal(call.key, transactionKey);
    assert.deepEqual(call.options, {
      keychainService: "com.fuelops.oidc.pkce.v1",
      keychainAccessible: 4,
      requireAuthentication: false,
    });
  }
  await assert.rejects(h.platform.secureStore.setItem("access-token", "synthetic"),
    error => error.code === "native_oidc_storage_key_rejected");
  await assert.rejects(h.platform.secureStore.getItem("refresh-token"),
    error => error.code === "native_oidc_storage_key_rejected");
});

test("secure storage rejects oversized and non-ASCII transaction payloads", async () => {
  const h = harness();
  await assert.rejects(h.platform.secureStore.setItem(transactionKey, "x".repeat(1025)),
    error => error.code === "native_oidc_secure_store_unavailable");
  await assert.rejects(h.platform.secureStore.setItem(transactionKey, "\u00e9"),
    error => error.code === "native_oidc_secure_store_unavailable");
  h.secureStoreModule.getItemAsync = async () => "x".repeat(1025);
  await assert.rejects(h.platform.secureStore.getItem(transactionKey),
    error => error.code === "native_oidc_secure_store_unavailable");
});

test("random adapter uses exactly 32 native random bytes and returns unpadded base64url", async () => {
  const h = harness();
  const value = await h.platform.randomBase64Url();
  assert.equal(value, Buffer.from(Uint8Array.from({ length: 32 }, (_, index) => index)).toString("base64url"));
  assert.match(value, /^[A-Za-z0-9_-]{43}$/);
});

test("digest adapter computes SHA-256 with native BASE64 output and converts to base64url", async () => {
  const h = harness();
  const verifier = "V".repeat(43);
  const value = await h.platform.sha256Base64Url(verifier);
  assert.equal(value, createHash("sha256").update(verifier, "utf8").digest("base64url"));
  await assert.rejects(h.platform.sha256Base64Url("not-a-pkce-verifier"),
    error => error.code === "native_oidc_crypto_unavailable");
});

test("authorization URL contains only validated code-flow parameters", () => {
  const url = new URL(buildNativeAuthorizationUrl({ ...discoveryInput, request }));
  assert.equal(url.origin, "https://issuer.synthetic.invalid");
  assert.equal(url.pathname, "/authorize");
  assert.deepEqual([...url.searchParams.entries()].sort(), [
    ["client_id", request.clientId],
    ["code_challenge", request.codeChallenge],
    ["code_challenge_method", "S256"],
    ["nonce", request.nonce],
    ["redirect_uri", redirectUri],
    ["response_type", "code"],
    ["scope", "openid profile"],
    ["state", request.state],
  ].sort(([left], [right]) => left.localeCompare(right)));
  assert.equal(url.searchParams.has("code_verifier"), false);
});

test("system authentication session uses the exact redirect and returns its callback URL", async () => {
  const h = harness();
  const callback = await h.platform.openAuthorizationSession({ ...discoveryInput, request });
  assert.equal(callback, h.browserResult.url);
  assert.equal(h.browserCalls.length, 1);
  assert.equal(h.browserCalls[0].redirect, redirectUri);
  assert.equal(new URL(h.browserCalls[0].url).searchParams.get("state"), request.state);
});

test("browser cancellation and unexpected results fail with fixed errors", async () => {
  const h = harness();
  h.webBrowserModule.openAuthSessionAsync = async () => ({ type: "cancel" });
  await assert.rejects(h.platform.openAuthorizationSession({ ...discoveryInput, request }),
    error => error.code === "native_oidc_authorization_cancelled");
  h.webBrowserModule.openAuthSessionAsync = async () => ({ type: "opened" });
  await assert.rejects(h.platform.openAuthorizationSession({ ...discoveryInput, request }),
    error => error.code === "native_oidc_authorization_session_failed");
});

test("issuer, endpoint host and redirect mismatches are rejected before browser launch", async () => {
  const h = harness();
  const wrongIssuer = { ...discoveryInput, expectedIssuer: "https://other.synthetic.invalid" };
  await assert.rejects(h.platform.openAuthorizationSession({ ...wrongIssuer, request }),
    error => error.code === "native_oidc_invalid_discovery");
  const wrongEndpoint = { ...metadata, authorization_endpoint: "http://issuer.synthetic.invalid/authorize" };
  await assert.rejects(h.platform.openAuthorizationSession({ ...discoveryInput, metadata: wrongEndpoint, request }));
  const disallowedEndpoint = { ...metadata, authorization_endpoint: "https://evil.synthetic.invalid/authorize" };
  await assert.rejects(h.platform.openAuthorizationSession({ ...discoveryInput, metadata: disallowedEndpoint, request }));
  const badRedirect = { ...request, redirectUri: "https://user:pass@evil.synthetic.invalid/callback" };
  await assert.rejects(h.platform.openAuthorizationSession({ ...discoveryInput, request: badRedirect }));
  assert.equal(h.browserCalls.length, 0);
});

test("provider exceptions are not exposed to callers", async () => {
  const h = harness();
  h.webBrowserModule.openAuthSessionAsync = async () => {
    throw new Error("synthetic-private-browser-detail");
  };
  await assert.rejects(h.platform.openAuthorizationSession({ ...discoveryInput, request }), error =>
    error.code === "native_oidc_authorization_session_failed" &&
    !error.message.includes("synthetic-private-browser-detail"));
});

test("native module construction rejects incomplete platform bindings", () => {
  assert.throws(() => createNativeOidcPlatform({}), /invalid_native_oidc_modules/);
});
