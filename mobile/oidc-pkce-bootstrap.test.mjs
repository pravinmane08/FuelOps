import test from "node:test";
import assert from "node:assert/strict";
import { createOidcPkceBootstrap } from "./oidc-pkce-bootstrap.mjs";

const issuer = "https://issuer.synthetic.invalid";
const clientId = "fuelops-mobile-synthetic";
const redirectUri = "fuelops://oauth/callback";
const transactionKey = "fuelops.oidc.pkce.transaction.v1";
const startTime = 1_800_000_000_000;

function harness(overrides = {}) {
  const values = new Map();
  const calls = { random: 0, exchange: [], deletes: 0 };
  let clock = startTime;
  const secureStore = {
    async getItem(key) { return values.has(key) ? values.get(key) : null; },
    async setItem(key, value) { values.set(key, value); },
    async deleteItem(key) { calls.deletes++; values.delete(key); },
  };
  const randomBase64Url = async () => {
    calls.random++;
    return calls.random.toString(16).padStart(43, "0");
  };
  const sha256Base64Url = async (value) => {
    assert.equal(typeof value, "string");
    return "Z".repeat(43);
  };
  const exchangeAuthorizationCode = async (input) => {
    calls.exchange.push(input);
    return {
      verifiedIssuer: issuer,
      verifiedAudience: clientId,
      nonceVerified: true,
      session: {
        sessionId: "synthetic-session-01",
        accessToken: "synthetic-access-token",
        expiresAtMs: clock + 300_000,
      },
    };
  };
  const bootstrap = createOidcPkceBootstrap({
    issuer, clientId, redirectUri, secureStore, randomBase64Url,
    sha256Base64Url, exchangeAuthorizationCode, now: () => clock,
    ...overrides,
  });
  return {
    bootstrap, values, calls, secureStore,
    setClock(value) { clock = value; },
    callback(request, extras = {}) {
      const url = new URL(redirectUri);
      url.searchParams.set("code", "synthetic-authorization-code");
      url.searchParams.set("state", request.state);
      for (const [key, value] of Object.entries(extras)) url.searchParams.set(key, value);
      return url.toString();
    },
  };
}

test("creates an S256 request and keeps the verifier only in secure storage", async () => {
  const h = harness();
  const request = await h.bootstrap.beginAuthorization();
  assert.equal(request.responseType, "code");
  assert.equal(request.codeChallengeMethod, "S256");
  assert.match(request.codeChallenge, /^[A-Za-z0-9_-]{43}$/);
  assert.match(request.state, /^[A-Za-z0-9_-]{43}$/);
  assert.match(request.nonce, /^[A-Za-z0-9_-]{43}$/);
  assert.equal("codeVerifier" in request, false);
  const stored = JSON.parse(h.values.get(transactionKey));
  assert.match(stored.codeVerifier, /^[A-Za-z0-9_-]{43}$/);
  assert.equal(stored.issuer, issuer);
  assert.equal(stored.clientId, clientId);
});

test("valid callback consumes the transaction before exchanging and returns only a verified session", async () => {
  const h = harness();
  const request = await h.bootstrap.beginAuthorization();
  const session = await h.bootstrap.completeAuthorization(h.callback(request, { iss: issuer }));
  assert.deepEqual(session, {
    sessionId: "synthetic-session-01",
    accessToken: "synthetic-access-token",
    expiresAtMs: startTime + 300_000,
  });
  assert.equal(h.values.has(transactionKey), false);
  assert.equal(h.calls.exchange.length, 1);
  assert.equal(h.calls.exchange[0].issuer, issuer);
  assert.equal(h.calls.exchange[0].clientId, clientId);
  assert.equal(h.calls.exchange[0].nonce, request.nonce);
  assert.match(h.calls.exchange[0].codeVerifier, /^[A-Za-z0-9_-]{43}$/);
  assert.equal("codeVerifier" in session, false);
});

test("state mismatch does not consume the pending transaction", async () => {
  const h = harness();
  const request = await h.bootstrap.beginAuthorization();
  const wrong = new URL(h.callback(request));
  wrong.searchParams.set("state", "A".repeat(43));
  await assert.rejects(h.bootstrap.completeAuthorization(wrong.toString()),
    error => error.code === "oidc_state_mismatch");
  assert.equal(h.values.has(transactionKey), true);
  await h.bootstrap.completeAuthorization(h.callback(request));
  assert.equal(h.calls.exchange.length, 1);
});

test("rejects redirect mismatch, duplicate parameters, unknown parameters and issuer mismatch", async () => {
  for (const variant of ["redirect", "duplicate", "unknown", "issuer"]) {
    const h = harness();
    const request = await h.bootstrap.beginAuthorization();
    let callback = h.callback(request);
    if (variant === "redirect") callback = callback.replace("oauth/callback", "other/callback");
    if (variant === "duplicate") callback += "&state=" + request.state;
    if (variant === "unknown") callback += "&access_token=synthetic-token";
    if (variant === "issuer") callback += "&iss=https%3A%2F%2Fevil.synthetic.invalid";
    await assert.rejects(h.bootstrap.completeAuthorization(callback));
    assert.equal(h.values.has(transactionKey), true, variant);
    assert.equal(h.calls.exchange.length, 0, variant);
  }
});

test("expired transactions are deleted and never exchanged", async () => {
  const h = harness();
  const request = await h.bootstrap.beginAuthorization();
  h.setClock(startTime + 5 * 60_000 + 1);
  await assert.rejects(h.bootstrap.completeAuthorization(h.callback(request)),
    error => error.code === "oidc_authorization_expired");
  assert.equal(h.values.has(transactionKey), false);
  assert.equal(h.calls.exchange.length, 0);
});

test("authorization error consumes state and exposes no provider description", async () => {
  const h = harness();
  const request = await h.bootstrap.beginAuthorization();
  const url = new URL(redirectUri);
  url.searchParams.set("state", request.state);
  url.searchParams.set("error", "access_denied");
  url.searchParams.set("error_description", "synthetic-private-provider-detail");
  await assert.rejects(h.bootstrap.completeAuthorization(url.toString()), error =>
    error.code === "oidc_authorization_denied" &&
    !error.message.includes("synthetic-private-provider-detail"));
  assert.equal(h.values.has(transactionKey), false);
  assert.equal(h.calls.exchange.length, 0);
});

test("rejects a token exchange without explicit issuer, audience and nonce verification", async () => {
  const h = harness({
    exchangeAuthorizationCode: async () => ({
      verifiedIssuer: issuer,
      verifiedAudience: clientId,
      nonceVerified: false,
      session: { sessionId: "synthetic-session-01", accessToken: "synthetic", expiresAtMs: startTime + 1_000 },
    }),
  });
  const request = await h.bootstrap.beginAuthorization();
  await assert.rejects(h.bootstrap.completeAuthorization(h.callback(request)),
    error => error.code === "oidc_identity_not_verified");
  assert.equal(h.values.has(transactionKey), false);
});

test("replay is rejected because the transaction was consumed before exchange", async () => {
  const h = harness();
  const request = await h.bootstrap.beginAuthorization();
  const callback = h.callback(request);
  await h.bootstrap.completeAuthorization(callback);
  await assert.rejects(h.bootstrap.completeAuthorization(callback),
    error => error.code === "oidc_no_pending_authorization");
  assert.equal(h.calls.exchange.length, 1);
});

test("a second begin is rejected while a valid transaction is pending", async () => {
  const h = harness();
  await h.bootstrap.beginAuthorization();
  await assert.rejects(h.bootstrap.beginAuthorization(),
    error => error.code === "oidc_authorization_in_progress");
  assert.equal(h.calls.random, 3);
});

test("cancel and dispose clear the secure transaction", async () => {
  const h = harness();
  await h.bootstrap.beginAuthorization();
  await h.bootstrap.cancelAuthorization();
  assert.equal(h.values.has(transactionKey), false);
  await h.bootstrap.beginAuthorization();
  await h.bootstrap.dispose();
  assert.equal(h.values.has(transactionKey), false);
  await assert.rejects(h.bootstrap.beginAuthorization(),
    error => error.code === "oidc_pkce_disposed");
});

test("dispose aborts an in-flight token exchange and prevents session handoff", async () => {
  const h = harness({
    exchangeAuthorizationCode: async ({ signal }) => new Promise((resolve, reject) => {
      signal.addEventListener("abort", () => reject(new Error("synthetic-abort")), { once: true });
    }),
  });
  const request = await h.bootstrap.beginAuthorization();
  const pending = h.bootstrap.completeAuthorization(h.callback(request));
  await new Promise(resolve => setImmediate(resolve));
  await h.bootstrap.dispose();
  await assert.rejects(pending, error => error.code === "oidc_pkce_disposed");
  assert.equal(h.values.has(transactionKey), false);
});

test("secure-store deletion failure prevents token exchange", async () => {
  const h = harness();
  const request = await h.bootstrap.beginAuthorization();
  h.secureStore.deleteItem = async () => { throw new Error("synthetic-storage-detail"); };
  await assert.rejects(h.bootstrap.completeAuthorization(h.callback(request)),
    error => error.code === "oidc_secure_store_unavailable");
  assert.equal(h.calls.exchange.length, 0);
});

test("rejects invalid crypto output and invalid configuration", async () => {
  const bad = harness({ randomBase64Url: async () => "not-cryptographic" });
  await assert.rejects(bad.bootstrap.beginAuthorization(),
    error => error.code === "oidc_crypto_unavailable");
  assert.throws(() => createOidcPkceBootstrap({
    issuer: "http://issuer.synthetic.invalid", clientId, redirectUri,
    secureStore: bad.secureStore,
    randomBase64Url: async () => "A".repeat(43),
    sha256Base64Url: async () => "B".repeat(43),
    exchangeAuthorizationCode: async () => ({}),
  }), /invalid_oidc_issuer/);
});

test("requires the authorization response issuer when pinned discovery metadata advertises it", async () => {
  const h = harness({ requireIssuerResponseParameter: true });
  const request = await h.bootstrap.beginAuthorization();

  await assert.rejects(h.bootstrap.completeAuthorization(h.callback(request)),
    error => error.code === "oidc_issuer_mismatch");
  assert.equal(h.values.has(transactionKey), true);
  assert.equal(h.calls.exchange.length, 0);

  const session = await h.bootstrap.completeAuthorization(
    h.callback(request, { iss: issuer }),
  );
  assert.equal(session.sessionId, "synthetic-session-01");
  assert.equal(h.calls.exchange.length, 1);
});
