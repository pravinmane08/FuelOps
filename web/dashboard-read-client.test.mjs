import test from "node:test";
import assert from "node:assert/strict";
import {
  createDashboardReadClient, DashboardReadError,
  validateMovementPage, validateShiftPage,
} from "./dashboard-read-client.mjs";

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
  reference: "delivery-1", actor: "operator-a",
};
const shift = {
  shift_id: "shift-1", state: "OPEN",
  open: { id: 2, ...scope, shift_id: "shift-1",
    opening_meter_litres: "100.000", actor: "operator-a" },
  close: null, approval: null,
};
function page(items, next_cursor = null, limit = 25) {
  return { ...scope, limit, items, next_cursor };
}

test("same-origin client reads balance and scoped cursor pages without browser bearer tokens", async () => {
  const calls = [];
  const client = createDashboardReadClient({
    origin: "https://fuelops.synthetic.invalid",
    fetchImpl: async (url, options) => {
      calls.push({ url: new URL(url), options });
      if (new URL(url).pathname.endsWith("/stock/diesel"))
        return response({ ...scope, balance_litres: "10.000" });
      if (new URL(url).pathname.endsWith("/movements"))
        return response(page([movement], null, 1));
      return response(page([shift], null, 1));
    },
  });
  assert.equal((await client.readBalance("station-1", "diesel")).balance_litres, "10.000");
  assert.equal((await client.readMovements("station-1", "diesel", { limit: 1 })).items[0].id, 1);
  assert.equal((await client.readShifts("station-1", "diesel", { limit: 1 })).items[0].shift_id, "shift-1");
  assert.equal(calls.length, 3);
  for (const call of calls) {
    assert.equal(call.options.method, "GET");
    assert.equal(call.options.credentials, "same-origin");
    assert.equal(call.options.cache, "no-store");
    assert.equal(call.options.redirect, "error");
    assert.equal(call.options.headers.Accept, "application/json");
    assert.equal(call.options.headers.Authorization, undefined);
    assert.equal(call.url.origin, "https://fuelops.synthetic.invalid");
    assert.equal(call.url.searchParams.has("tenant"), false);
    assert.equal(call.url.searchParams.has("actor"), false);
  }
});

test("cursor pages pass only the server cursor and requested bounded limit", async () => {
  let requested;
  const client = createDashboardReadClient({
    origin: "https://fuelops.synthetic.invalid",
    fetchImpl: async (url) => {
      requested = new URL(url);
      return response(page([{ ...movement, id: 8 }], null, 2));
    },
  });
  await client.readMovements("station-1", "diesel", { after: 7, limit: 2 });
  assert.equal(requested.searchParams.get("after"), "7");
  assert.equal(requested.searchParams.get("limit"), "2");
  assert.equal(requested.searchParams.get("product"), "diesel");
});

test("rejects cross-scope, malformed and non-monotonic pages", () => {
  assert.throws(() => validateMovementPage(page([{ ...movement, tenant: "tenant-b" }]), scope, 25),
    /invalid_movement_scope/);
  assert.throws(() => validateMovementPage(page([{ ...movement, id: 0 }]), scope, 25),
    /invalid_movement_id/);
  assert.throws(() => validateMovementPage(page([movement, movement]), scope, 25),
    /invalid_movement_order/);
  assert.throws(() => validateShiftPage(page([{ ...shift, state: "APPROVED" }]), scope, 25),
    /invalid_shift_state/);
});

test("validates closed shift money and signed volume variance", () => {
  const closed = {
    ...shift, state: "CLOSED",
    close: {
      tenant: "tenant-a", station: "station-1", product: "diesel", shift_id: "shift-1",
      opening_meter_litres: "100.000", closing_meter_litres: "109.000",
      meter_volume_litres: "9.000", ledger_dispensed_litres: "10.000",
      volume_variance_litres: "-1.000", rate_rupees_per_litre: "60.00",
      expected_rupees: "540.00", collected_rupees: "530.00",
      cash_variance_rupees: "-10.00", actor: "operator-a",
    },
  };
  assert.equal(validateShiftPage(page([closed]), scope, 25).items[0].close.volume_variance_litres,
    "-1.000");
});

test("rejects unsafe or inconsistent cursors and limits", async () => {
  assert.throws(() => validateMovementPage(page([movement], 2, 1), scope, 1),
    /invalid_movement_cursor/);
  assert.throws(() => validateShiftPage(page([shift], Number.MAX_SAFE_INTEGER + 1, 1), scope, 1),
    /invalid_shift_page_cursor/);
  const client = createDashboardReadClient({
    origin: "https://fuelops.synthetic.invalid", fetchImpl: async () => response(page([], null, 25)),
  });
  await assert.rejects(client.readMovements("station-1", "diesel", { after: -1 }), /invalid_cursor/);
  await assert.rejects(client.readShifts("station-1", "diesel", { limit: 101 }), /invalid_limit/);
});

test("rejects tenant changes between pages and dashboard resources", async () => {
  let calls = 0;
  const client = createDashboardReadClient({
    origin: "https://fuelops.synthetic.invalid",
    fetchImpl: async () => {
      calls++;
      return response(calls === 1
        ? { ...scope, balance_litres: "10.000" }
        : { tenant: "tenant-b", station: "station-1", product: "diesel",
            limit: 25, items: [], next_cursor: null });
    },
  });
  await client.readBalance("station-1", "diesel");
  await assert.rejects(client.readMovements("station-1", "diesel"), /tenant_scope_changed/);
});

test("surfaces only bounded authentication and authorization status", async () => {
  const client = createDashboardReadClient({
    origin: "https://fuelops.synthetic.invalid",
    fetchImpl: async () => response({ error: "private detail" }, 401),
  });
  await assert.rejects(client.readBalance("station-1", "diesel"),
    (error) => error instanceof DashboardReadError && error.status === 401 &&
      error.message === "dashboard_read_unavailable");
  const forbidden = createDashboardReadClient({
    origin: "https://fuelops.synthetic.invalid", fetchImpl: async () => response({}, 403),
  });
  await assert.rejects(forbidden.readMovements("station-1", "diesel"),
    (error) => error instanceof DashboardReadError && error.status === 403);
});

test("rejects non-JSON responses and non-origin base URLs", async () => {
  assert.throws(() => createDashboardReadClient({
    origin: "https://fuelops.synthetic.invalid/path", fetchImpl: async () => response({}),
  }), /invalid_origin/);
  const client = createDashboardReadClient({
    origin: "https://fuelops.synthetic.invalid",
    fetchImpl: async () => response("<html>login</html>", 200, "text/html"),
  });
  await assert.rejects(client.readBalance("station-1", "diesel"), /invalid_content_type/);
});

test("web preview remains opt-in, read-only and avoids unsafe DOM sinks", async () => {
  const { readFile } = await import("node:fs/promises");
  const html = await readFile(new URL("./dashboard-api-preview.html", import.meta.url), "utf8");
  const script = await readFile(new URL("./dashboard-api-preview.mjs", import.meta.url), "utf8");
  assert.match(html, /SYNTHETIC DATA/);
  assert.match(html, /aria-live="polite"/);
  assert.match(script, /readBalance/);
  assert.match(script, /readMovements/);
  assert.match(script, /readShifts/);
  assert.doesNotMatch(script, /innerHTML|localStorage|sessionStorage|Authorization\s*:/);
});
