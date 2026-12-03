import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createReadClient, milliLitres, validatePage } from "./read-client.mjs";

const tenant = "tenant-a", station = "station-1", product = "diesel";
const movement = (id, overrides = {}) => ({
  id, tenant, station, product, kind: "RECEIPT", quantity_litres: "10.000",
  reference: "delivery-1", actor: "synthetic-operator", ...overrides,
});
const opened = {
  id: 1, tenant, station, product, shift_id: "shift-1",
  opening_meter_litres: "100.000", actor: "synthetic-operator",
};
const closed = {
  id: 2, tenant, station, product, shift_id: "shift-1",
  opening_meter_litres: "100.000", closing_meter_litres: "110.000",
  meter_volume_litres: "10.000", ledger_dispensed_litres: "9.000",
  volume_variance_litres: "1.000", rate_rupees_per_litre: "60.00",
  expected_rupees: "600.00", collected_rupees: "590.00",
  cash_variance_rupees: "-10.00", actor: "synthetic-supervisor",
};
const approval = {
  id: 3, tenant, station, shift_id: "shift-1", close_id: 2,
  actor: "synthetic-supervisor",
};
const page = (items, next_cursor = null, limit = 25) => ({
  tenant, station, product, limit, items, next_cursor,
});
const json = (value, status = 200, type = "application/json") =>
  new Response(JSON.stringify(value), { status, headers: { "Content-Type": type } });

test("same-origin GETs use bounded scope and never send browser tokens", async () => {
  const calls = [];
  const client = createReadClient({
    origin: "https://synthetic.invalid",
    fetchImpl: async (url, options) => {
      calls.push({ url, options });
      if (url.includes("/stock/")) return json({ tenant, station, product, balance_litres: "10.000" });
      return json(page([movement(1)]));
    },
  });
  assert.equal((await client.balance(station, product)).balance_litres, "10.000");
  assert.equal((await client.page("movements", station, product)).items[0].id, 1);
  assert.equal(calls[0].url, "https://synthetic.invalid/v1/stations/station-1/stock/diesel");
  assert.equal(calls[1].url, "https://synthetic.invalid/v1/stations/station-1/movements?product=diesel&after=0&limit=25");
  for (const { options } of calls) {
    assert.equal(options.method, "GET");
    assert.equal(options.credentials, "same-origin");
    assert.equal(options.cache, "no-store");
    assert.equal(options.redirect, "error");
    assert.deepEqual(options.headers, { Accept: "application/json" });
  }
  assert.throws(() => createReadClient({ origin: "https://synthetic.invalid/path", fetchImpl() {} }), /invalid_origin/);
  await assert.rejects(client.page("movements", "../other", product), /invalid_station/);
  await assert.rejects(client.page("movements", station, product, 0, 101), /invalid_page_query/);
  await assert.rejects(client.page("unknown", station, product), /invalid_page_kind/);
});

test("pages enforce scope, order, cursor and lifecycle consistency", () => {
  assert.equal(milliLitres("10.125"), 10125);
  assert.equal(milliLitres("-1.000", { signed: true }), -1000);
  assert.throws(() => milliLitres("-1.000"), /invalid_quantity/);
  assert.throws(() => milliLitres("1.00"), /invalid_quantity/);
  assert.equal(validatePage(page([movement(1)]), "movements", station, product, 0, 25).items.length, 1);
  assert.throws(() => validatePage(page([movement(1, { tenant: "tenant-b" })]),
    "movements", station, product, 0, 25), /scope_mismatch/);
  assert.throws(() => validatePage(page([movement(1), movement(1)]),
    "movements", station, product, 0, 25), /invalid_page_order/);
  assert.throws(() => validatePage(page([movement(1)], 1),
    "movements", station, product, 0, 25), /invalid_cursor/);
  const item = { shift_id: "shift-1", state: "APPROVED", open: opened, close: closed, approval };
  assert.equal(validatePage(page([item]), "shifts", station, product, 0, 25).items[0].state, "APPROVED");
  assert.throws(() => validatePage(page([{ ...item, approval: { ...approval, close_id: 99 } }]),
    "shifts", station, product, 0, 25), /scope_mismatch/);
  assert.throws(() => validatePage(page([{ ...item, state: "OPEN" }]),
    "shifts", station, product, 0, 25), /invalid_lifecycle/);
  assert.throws(() => validatePage(page([{ ...item, close: { ...closed, cash_variance_rupees: "bad" } }]),
    "shifts", station, product, 0, 25), /invalid_money/);
  const open = { shift_id: "shift-1", state: "OPEN", open: opened, close: null, approval: null };
  assert.equal(validatePage(page([open]), "shifts", station, product, 0, 25).items[0].state, "OPEN");
});

test("empty pages and HTTP/content failures fail closed", async () => {
  let response = json(page([]));
  const client = createReadClient({ origin: "https://synthetic.invalid", fetchImpl: async () => response });
  assert.deepEqual((await client.page("movements", station, product)).items, []);
  response = json({ error: "do not display this" }, 403);
  await assert.rejects(client.page("movements", station, product),
    (error) => error.message === "read_unavailable" && error.status === 403);
  response = json(page([]), 200, "text/html");
  await assert.rejects(client.page("movements", station, product), /invalid_content_type/);
  response = json({ tenant, station, product: "petrol", balance_litres: "10.000" });
  await assert.rejects(client.balance(station, product), /scope_mismatch/);
});

test("preview is accessible, read-only and separate from the offline fixture", async () => {
  const html = await readFile(new URL("./read-preview.html", import.meta.url), "utf8");
  const script = await readFile(new URL("./read-preview.mjs", import.meta.url), "utf8");
  for (const id of ["station", "product", "limit"]) {
    assert.match(html, new RegExp('label for="' + id + '"'));
    assert.match(html, new RegExp('id="' + id + '"'));
  }
  assert.match(html, /aria-live="polite"/);
  assert.match(html, /No browser token storage/);
  assert.match(script, /AbortController/);
  assert.match(script, /current !== generation/);
  assert.doesNotMatch(script, /localStorage|sessionStorage|innerHTML|Authorization|method:\s*["'](?:POST|PUT|DELETE|PATCH)/i);
});
