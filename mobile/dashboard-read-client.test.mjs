import test from "node:test";
import assert from "node:assert/strict";
import {
  createMobileDashboardReadClient,
  DashboardReadError,
} from "./dashboard-read-client.mjs";
import {
  configureMobileDashboard,
  getMobileDashboardClient,
  getMobileDashboardConnectivity,
  subscribeMobileDashboard,
  subscribeMobileConnectivity,
} from "./dashboard-runtime.mjs";

function response(body, status = 200, type = "application/json") {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (name) => name.toLowerCase() === "content-type" ? type : null },
    json: async () => body,
  };
}
const scope = { tenant: "tenant-a", station: "station-1", product: "diesel" };
const movement = {
  id: 1, ...scope, kind: "RECEIPT", quantity_litres: "10.000",
  reference: "synthetic-delivery-1", actor: "synthetic-operator-a",
};
const shift = {
  shift_id: "shift-1", state: "OPEN",
  open: {
    id: 2, ...scope, shift_id: "shift-1",
    opening_meter_litres: "100.000", actor: "synthetic-operator-a",
  },
  close: null, approval: null,
};
function page(items, next_cursor = null, limit = 25) {
  return { ...scope, limit, items, next_cursor };
}
function clientOptions(fetchImpl, getAccessToken = async () => "synthetic-access-token-001") {
  return { origin: "https://fuelops.synthetic.invalid", fetchImpl, getAccessToken };
}

test("native client sends a fresh short-lived bearer token for GET-only reads", async () => {
  const calls = [];
  const issued = [];
  const client = createMobileDashboardReadClient(clientOptions(
    async (url, options) => {
      calls.push({ url: new URL(url), options });
      if (new URL(url).pathname.endsWith("/stock/diesel"))
        return response({ ...scope, balance_litres: "10.000" });
      if (new URL(url).pathname.endsWith("/movements")) return response(page([movement]));
      return response(page([shift]));
    },
    async () => {
      const token = "synthetic-access-token-" + String(issued.length + 1).padStart(3, "0");
      issued.push(token);
      return token;
    },
  ));
  assert.equal((await client.readBalance("station-1", "diesel")).balance_litres, "10.000");
  assert.equal((await client.readMovements("station-1", "diesel")).items[0].id, 1);
  assert.equal((await client.readShifts("station-1", "diesel")).items[0].shift_id, "shift-1");
  assert.equal(calls.length, 3);
  assert.equal(issued.length, 3);
  assert.deepEqual(calls.map((call) => call.options.headers.Authorization),
    issued.map((token) => "Bearer " + token));
  for (const call of calls) {
    assert.equal(call.options.method, "GET");
    assert.equal(call.options.cache, "no-store");
    assert.equal(call.options.redirect, "error");
    assert.equal(call.options.headers.Accept, "application/json");
    assert.equal(call.options.credentials, undefined);
    assert.equal(call.url.origin, "https://fuelops.synthetic.invalid");
    assert.equal(call.url.searchParams.has("tenant"), false);
    assert.equal(call.url.searchParams.has("actor"), false);
  }
  assert.deepEqual(Object.keys(client).sort(), ["readBalance", "readMovements", "readShifts"]);
});

test("mobile pages use the server cursor and a bounded page size", async () => {
  let requested;
  const client = createMobileDashboardReadClient(clientOptions(async (url) => {
    requested = new URL(url);
    return response(page([{ ...movement, id: 8 }], null, 2));
  }));
  await client.readMovements("station-1", "diesel", { after: 7, limit: 2 });
  assert.equal(requested.searchParams.get("after"), "7");
  assert.equal(requested.searchParams.get("limit"), "2");
  assert.equal(requested.searchParams.get("product"), "diesel");
});

test("mobile client rejects insecure, credentialed and path-bearing origins", () => {
  const fetchImpl = async () => response({});
  const getAccessToken = async () => "synthetic-access-token-001";
  assert.throws(() => createMobileDashboardReadClient({
    origin: "http://fuelops.synthetic.invalid", fetchImpl, getAccessToken,
  }), /https_origin_required/);
  assert.throws(() => createMobileDashboardReadClient({
    origin: "https://fuelops.synthetic.invalid/api", fetchImpl, getAccessToken,
  }), /https_origin_required/);
  assert.throws(() => createMobileDashboardReadClient({
    origin: "https://user:pass@fuelops.synthetic.invalid", fetchImpl, getAccessToken,
  }), /https_origin_required/);
  assert.throws(() => createMobileDashboardReadClient({
    origin: "https://fuelops.synthetic.invalid", fetchImpl,
  }), /invalid_access_token_provider/);
});

test("missing, malformed or failed native sessions fail as generic 401 without a request", async () => {
  let calls = 0;
  const fetchImpl = async () => {
    calls++;
    return response({});
  };
  for (const getAccessToken of [
    async () => null,
    async () => " synthetic-access-token ",
    async () => "Bearer synthetic-access-token",
    async () => { throw new Error("private native auth detail"); },
  ]) {
    const client = createMobileDashboardReadClient(clientOptions(fetchImpl, getAccessToken));
    await assert.rejects(client.readBalance("station-1", "diesel"),
      (error) => error instanceof DashboardReadError &&
        error.status === 401 && error.message === "dashboard_read_unavailable");
  }
  assert.equal(calls, 0);
});

test("401 and 403 responses remain distinct without exposing response bodies", async () => {
  const unauthorized = createMobileDashboardReadClient(clientOptions(
    async () => response({ error: "synthetic private detail" }, 401),
  ));
  await assert.rejects(unauthorized.readBalance("station-1", "diesel"),
    (error) => error instanceof DashboardReadError && error.status === 401 &&
      error.message === "dashboard_read_unavailable");
  const forbidden = createMobileDashboardReadClient(clientOptions(
    async () => response({ error: "synthetic private detail" }, 403),
  ));
  await assert.rejects(forbidden.readMovements("station-1", "diesel"),
    (error) => error instanceof DashboardReadError && error.status === 403 &&
      error.message === "dashboard_read_unavailable");
});

test("shared response validation rejects cross-tenant changes and malformed pages", async () => {
  let calls = 0;
  const client = createMobileDashboardReadClient(clientOptions(async () => {
    calls++;
    if (calls === 1) return response({ ...scope, balance_litres: "10.000" });
    return response({
      tenant: "tenant-b", station: "station-1", product: "diesel",
      limit: 25, items: [], next_cursor: null,
    });
  }));
  await client.readBalance("station-1", "diesel");
  await assert.rejects(client.readMovements("station-1", "diesel"), /tenant_scope_changed/);
  const malformed = createMobileDashboardReadClient(clientOptions(
    async () => response(page([{ ...movement, id: 0 }])),
  ));
  await assert.rejects(malformed.readMovements("station-1", "diesel"), /invalid_movement_id/);
});

test("runtime installs and disposes an injected native provider without persisting tokens", () => {
  assert.equal(getMobileDashboardClient(), null);
  const dispose = configureMobileDashboard(clientOptions(async () => response({})));
  const client = getMobileDashboardClient();
  assert.ok(client);
  assert.deepEqual(Object.keys(client).sort(), ["readBalance", "readMovements", "readShifts"]);
  dispose();
  assert.equal(getMobileDashboardClient(), null);
});


test("native session cancellation interrupts a provider that ignores AbortSignal", async () => {
  let resolveToken;
  let fetchCalls = 0;
  const controller = new AbortController();
  const client = createMobileDashboardReadClient(clientOptions(
    async () => { fetchCalls++; return response({ ...scope, balance_litres: "10.000" }); },
    () => new Promise((resolve) => { resolveToken = resolve; }),
  ));
  const pending = client.readBalance("station-1", "diesel", controller.signal);
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(typeof resolveToken, "function");
  controller.abort();
  await assert.rejects(pending, (error) => error.name === "AbortError");
  resolveToken("synthetic-access-token-late");
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(fetchCalls, 0);
});

test("disposing a native session aborts in-flight reads and revokes stale clients", async () => {
  let requestSignal;
  let fetchCalls = 0;
  const dispose = configureMobileDashboard(clientOptions((_url, options) => {
    fetchCalls++;
    requestSignal = options.signal;
    return new Promise((_resolve, reject) => {
      const abort = () => {
        const error = new Error("aborted");
        error.name = "AbortError";
        reject(error);
      };
      if (options.signal.aborted) abort();
      else options.signal.addEventListener("abort", abort, { once: true });
    });
  }));
  const client = getMobileDashboardClient();
  const pending = client.readBalance("station-1", "diesel");
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(fetchCalls, 1);
  dispose();
  assert.equal(requestSignal.aborted, true);
  await assert.rejects(pending, (error) => error.name === "AbortError");
  assert.equal(getMobileDashboardClient(), null);
  await assert.rejects(client.readBalance("station-1", "diesel"),
    (error) => error.name === "AbortError");
  assert.equal(fetchCalls, 1);
});

test("caller cancellation aborts an in-flight cursor page request", async () => {
  let requestSignal;
  let fetchCalls = 0;
  const dispose = configureMobileDashboard(clientOptions((_url, options) => {
    fetchCalls++;
    requestSignal = options.signal;
    return new Promise((_resolve, reject) => {
      const abort = () => {
        const error = new Error("aborted");
        error.name = "AbortError";
        reject(error);
      };
      if (options.signal.aborted) abort();
      else options.signal.addEventListener("abort", abort, { once: true });
    });
  }));
  const client = getMobileDashboardClient();
  const controller = new AbortController();
  const pending = client.readMovements("station-1", "diesel", {
    after: 25, limit: 25, signal: controller.signal,
  });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(fetchCalls, 1);
  controller.abort();
  assert.equal(requestSignal.aborted, true);
  await assert.rejects(pending, (error) => error.name === "AbortError");
  dispose();
});

test("replacing a native session revokes the old client and notifies subscribers", () => {
  const observed = [];
  const unsubscribe = subscribeMobileDashboard(() => observed.push(getMobileDashboardClient()));
  const disposeFirst = configureMobileDashboard(clientOptions(async () => response({})));
  const firstClient = getMobileDashboardClient();
  const disposeSecond = configureMobileDashboard(clientOptions(async () => response({})));
  const secondClient = getMobileDashboardClient();
  assert.notEqual(firstClient, secondClient);
  assert.equal(observed.length, 2);
  disposeFirst();
  assert.equal(getMobileDashboardClient(), secondClient);
  disposeSecond();
  assert.equal(getMobileDashboardClient(), null);
  assert.equal(observed.length, 3);
  unsubscribe();
});

test("Expo screen exposes opt-in API loading, empty, auth, error and cursor states", async () => {
  const { readFile } = await import("node:fs/promises");
  const app = await readFile(new URL("./App.js", import.meta.url), "utf8");
  assert.match(app, /getMobileDashboardClient/);
  assert.match(app, /subscribeMobileDashboard/);
  assert.match(app, /setApiData\(emptyApiState\(getMobileDashboardClient\(\) \? "loading" : "unconfigured"\)\)/);
  assert.match(app, /runtimeRevision/);
  assert.match(app, /const paginationController = useRef\(null\)/);
  assert.match(app, /paginationController\.current\.abort\(\)/);
  assert.match(app, /after: cursor, limit: 25, signal: controller\.signal/);
  assert.match(app, /controller\.signal\.aborted/);
  assert.match(app, /Loading dashboard data/);
  assert.match(app, /No movements returned/);
  assert.match(app, /No shifts returned/);
  assert.match(app, /Authentication required/);
  assert.match(app, /not authorized/);
  assert.match(app, /Load more movements/);
  assert.match(app, /Load more shifts/);
  assert.match(app, /Previously loaded facts remain visible/);
  assert.match(app, /Offline synthetic viewer/);
  assert.doesNotMatch(app, /AsyncStorage|localStorage|sessionStorage|Authorization\s*:/);
});


test("native connectivity transitions abort offline reads and resume fresh reads online", async () => {
  let publish;
  let requestSignal;
  let fetchCalls = 0;
  let stopCalls = 0;
  const dispose = configureMobileDashboard({
    ...clientOptions((_url, options) => {
      fetchCalls++;
      requestSignal = options.signal;
      if (fetchCalls === 1) {
        return new Promise((_resolve, reject) => {
          const abort = () => {
            const error = new Error("aborted");
            error.name = "AbortError";
            reject(error);
          };
          if (options.signal.aborted) abort();
          else options.signal.addEventListener("abort", abort, { once: true });
        });
      }
      return Promise.resolve(response({ ...scope, balance_litres: "10.000" }));
    }),
    subscribeConnectivity(listener) {
      publish = listener;
      listener({ isConnected: true, isInternetReachable: true });
      return () => { stopCalls++; };
    },
  });
  assert.equal(getMobileDashboardConnectivity(), "online");
  const observed = [];
  const unsubscribe = subscribeMobileConnectivity((state) => observed.push(state));
  const client = getMobileDashboardClient();
  const pending = client.readBalance("station-1", "diesel");
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(fetchCalls, 1);

  publish({ isConnected: false, isInternetReachable: false });
  assert.equal(getMobileDashboardConnectivity(), "offline");
  assert.equal(requestSignal.aborted, true);
  await assert.rejects(pending, (error) => error.name === "AbortError");
  await assert.rejects(client.readBalance("station-1", "diesel"),
    (error) => error.name === "AbortError");
  assert.equal(fetchCalls, 1, "offline reads must not reach fetch");

  publish({ isConnected: true, isInternetReachable: true });
  assert.equal(getMobileDashboardConnectivity(), "online");
  const fresh = await client.readBalance("station-1", "diesel");
  assert.equal(fresh.balance_litres, "10.000");
  assert.equal(fetchCalls, 2, "reconnect starts a fresh read, not a replay");

  dispose();
  assert.equal(stopCalls, 1);
  assert.equal(getMobileDashboardConnectivity(), "unknown");
  assert.deepEqual(observed, ["online", "offline", "online", "unknown"]);
  unsubscribe();
});

test("connectivity provider must return a teardown function", () => {
  assert.throws(() => configureMobileDashboard({
    ...clientOptions(async () => response({ ...scope, balance_litres: "10.000" })),
    subscribeConnectivity: () => undefined,
  }), /invalid_connectivity_subscription/);
  assert.equal(getMobileDashboardClient(), null);
  assert.equal(getMobileDashboardConnectivity(), "unknown");
});

test("runtime disposes provider-owned OIDC session state on replacement and teardown", () => {
  let firstDisposed = 0;
  let secondDisposed = 0;
  const firstProvider = async () => "synthetic-session-a-token";
  firstProvider.dispose = () => { firstDisposed++; };
  const secondProvider = async () => "synthetic-session-b-token";
  secondProvider.dispose = () => { secondDisposed++; };

  const disposeFirst = configureMobileDashboard(clientOptions(
    async () => response({ ...scope, balance_litres: "10.000" }),
    firstProvider,
  ));
  const disposeSecond = configureMobileDashboard(clientOptions(
    async () => response({ ...scope, balance_litres: "10.000" }),
    secondProvider,
  ));
  assert.equal(firstDisposed, 1, "replacing a runtime retires the old auth provider");
  disposeFirst();
  assert.equal(firstDisposed, 1, "a stale disposer cannot dispose twice");
  disposeSecond();
  assert.equal(secondDisposed, 1, "disposing the active runtime retires its auth provider");
});
