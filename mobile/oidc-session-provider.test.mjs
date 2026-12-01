import test from "node:test";
import assert from "node:assert/strict";
import { createOidcAccessTokenProvider } from "./oidc-session-provider.mjs";

const now = 1_800_000_000_000;
const expired = {
  sessionId: "synthetic-session-a",
  accessToken: "synthetic-expiring-access-token",
  expiresAtMs: now + 1_000,
};
const fresh = {
  sessionId: "synthetic-session-a",
  accessToken: "synthetic-refreshed-access-token",
  expiresAtMs: now + 600_000,
};

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

test("returns a sufficiently fresh SDK-verified session without refreshing", async () => {
  let refreshCalls = 0;
  const provider = createOidcAccessTokenProvider({
    getSession: async () => ({
      sessionId: "synthetic-session-a",
      accessToken: "synthetic-current-access-token",
      expiresAtMs: now + 120_000,
    }),
    refreshSession: async () => { refreshCalls++; return fresh; },
    now: () => now,
  });
  assert.equal(await provider(), "synthetic-current-access-token");
  assert.equal(refreshCalls, 0);
  provider.dispose();
});

test("refreshes expiring sessions and coalesces concurrent GET token requests", async () => {
  const refresh = deferred();
  const started = deferred();
  let refreshCalls = 0;
  const provider = createOidcAccessTokenProvider({
    getSession: async () => expired,
    refreshSession: async ({ signal }) => {
      refreshCalls++;
      assert.equal(signal.aborted, false);
      started.resolve();
      return refresh.promise;
    },
    now: () => now,
  });

  const requests = [provider(), provider(), provider(), provider()];
  await started.promise;
  assert.equal(refreshCalls, 1);
  refresh.resolve(fresh);
  assert.deepEqual(await Promise.all(requests), Array(4).fill(fresh.accessToken));
  provider.dispose();
});

test("cancelling one request does not cancel a refresh shared by another request", async () => {
  const refresh = deferred();
  const started = deferred();
  const controller = new AbortController();
  const provider = createOidcAccessTokenProvider({
    getSession: async () => expired,
    refreshSession: async () => {
      started.resolve();
      return refresh.promise;
    },
    now: () => now,
  });

  const cancelled = provider({ signal: controller.signal });
  const continuing = provider();
  await started.promise;
  controller.abort();
  await assert.rejects(cancelled, (error) => error.name === "AbortError");
  refresh.resolve(fresh);
  assert.equal(await continuing, fresh.accessToken);
  provider.dispose();
});

test("a changed native session aborts the previous session refresh", async () => {
  const refresh = deferred();
  const started = deferred();
  let sessionReads = 0;
  let refreshSignal;
  const nextSession = {
    sessionId: "synthetic-session-b",
    accessToken: "synthetic-account-b-access-token",
    expiresAtMs: now + 120_000,
  };
  const provider = createOidcAccessTokenProvider({
    getSession: async () => (++sessionReads === 1 ? expired : nextSession),
    refreshSession: async ({ signal }) => {
      refreshSignal = signal;
      started.resolve();
      return refresh.promise;
    },
    now: () => now,
  });

  const previous = provider();
  await started.promise;
  assert.equal(await provider(), nextSession.accessToken);
  assert.equal(refreshSignal.aborted, true);
  await assert.rejects(previous, (error) => error.name === "AbortError");
  provider.dispose();
});

test("refresh outage fails closed without returning an expired token or provider detail", async () => {
  const provider = createOidcAccessTokenProvider({
    getSession: async () => expired,
    refreshSession: async () => { throw new Error("synthetic-private-provider-detail"); },
    now: () => now,
  });
  await assert.rejects(provider(), (error) =>
    error.message === "oidc_session_unavailable" &&
    !error.message.includes("synthetic-private-provider-detail"));
  provider.dispose();
});

test("disposal aborts an outstanding refresh and rejects future token requests", async () => {
  const started = deferred();
  let refreshSignal;
  const provider = createOidcAccessTokenProvider({
    getSession: async () => expired,
    refreshSession: async ({ signal }) => {
      refreshSignal = signal;
      started.resolve();
      return new Promise(() => {});
    },
    now: () => now,
  });
  const pending = provider();
  await started.promise;
  provider.dispose();
  assert.equal(refreshSignal.aborted, true);
  await assert.rejects(pending, (error) => error.name === "AbortError");
  await assert.rejects(provider(), (error) => error.name === "AbortError");
});

test("rejects malformed SDK sessions and unsafe refresh windows", async () => {
  assert.throws(() => createOidcAccessTokenProvider({
    getSession: async () => null,
    refreshSession: async () => null,
    now: () => now,
    minimumValidityMs: 300_001,
  }), /invalid_oidc_refresh_window/);

  const provider = createOidcAccessTokenProvider({
    getSession: async () => ({
      sessionId: "synthetic-session-a",
      accessToken: "synthetic-access-token",
      expiresAtMs: "1800000001000",
    }),
    refreshSession: async () => fresh,
    now: () => now,
  });
  await assert.rejects(provider(), /oidc_session_unavailable/);
  provider.dispose();
});

test("refresh outage applies a bounded retry cooldown without stale-token fallback", async () => {
  let clock = now;
  let refreshCalls = 0;
  const provider = createOidcAccessTokenProvider({
    getSession: async () => ({
      ...expired,
      expiresAtMs: clock + 1_000,
    }),
    refreshSession: async () => {
      refreshCalls++;
      throw new Error("synthetic-issuer-outage-detail");
    },
    now: () => clock,
    refreshCooldownMs: 5_000,
  });

  await assert.rejects(provider(), /oidc_session_unavailable/);
  await assert.rejects(provider(), /oidc_session_unavailable/);
  assert.equal(refreshCalls, 1, "repeated GETs do not hammer an unavailable issuer");
  clock += 5_000;
  await assert.rejects(provider(), /oidc_session_unavailable/);
  assert.equal(refreshCalls, 2, "refresh can retry after the bounded cooldown");
  provider.dispose();
});
