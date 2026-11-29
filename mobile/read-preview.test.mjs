import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fixture } from "../web/synthetic-data.mjs";
import {
  createReadClient, cursorsFor, initialHistory, loadPreview, milliLitres,
  moveHistory, paise, statusFor, validatePage,
} from "./read-client.mjs";
import { createSyntheticReadTransport, SYNTHETIC_ORIGIN } from "./synthetic-read-transport.mjs";

const station = "station-a", product = "diesel";
const client = () => createReadClient({
  origin: SYNTHETIC_ORIGIN, fetchImpl: createSyntheticReadTransport(fixture),
});
const json = (value, status = 200, type = "application/json") => ({
  ok: status >= 200 && status < 300, status,
  headers: { get: () => type }, json: async () => value,
});

test("synthetic transport serves scoped balance and independent keyset pages", async () => {
  const api = client();
  const first = await loadPreview(api, station, product, cursorsFor(initialHistory()), 1);
  assert.equal(first.balance.balance_litres, "75.125");
  assert.equal(first.movements.items[0].kind, "RECEIPT");
  assert.equal(first.movements.next_cursor, 1);
  assert.equal(first.shifts.items[0].state, "APPROVED");
  assert.equal(first.shifts.items[0].close.cash_variance_rupees, "-10.00");
  const next = await loadPreview(api, station, product, { movements: 1, shifts: 0 }, 1);
  assert.equal(next.movements.items[0].kind, "DISPENSE");
  assert.equal(next.movements.next_cursor, null);
  assert.equal(next.shifts.items[0].shift_id, "shift-001");
  assert.equal(next.balance.balance_litres, "75.125");
  // Station B deliberately reuses scoped IDs but must not inherit A facts.
  const other = await loadPreview(api, "station-b", product, { movements: 0, shifts: 0 }, 1);
  assert.equal(other.balance.balance_litres, "40.000");
  assert.equal(other.shifts.items[0].state, "OPEN");
  assert.equal(other.shifts.items[0].close, null);
  assert.equal(other.movements.items[0].id, 1);
  const petrol = await loadPreview(api, station, "petrol", { movements: 0, shifts: 0 }, 1);
  assert.equal(petrol.balance.balance_litres, "80.000");
  assert.equal(petrol.shifts.items[0].state, "OPEN");
});

test("client permits only bounded HTTPS GETs and never sends credentials", async () => {
  const calls = [];
  const transport = createSyntheticReadTransport(fixture);
  const api = createReadClient({ origin: SYNTHETIC_ORIGIN, fetchImpl: async (url, options) => {
    calls.push({ url, options });
    return transport(url, options);
  } });
  await api.balance(station, product);
  await api.page("movements", station, product, 0, 1);
  assert.equal(calls[0].url, SYNTHETIC_ORIGIN + "/v1/stations/station-a/stock/diesel");
  assert.equal(calls[1].url, SYNTHETIC_ORIGIN + "/v1/stations/station-a/movements?product=diesel&after=0&limit=1");
  for (const { options } of calls) {
    assert.equal(options.method, "GET");
    assert.equal(options.credentials, "omit");
    assert.equal(options.cache, "no-store");
    assert.equal(options.redirect, "error");
    assert.deepEqual(options.headers, { Accept: "application/json" });
  }
  assert.throws(() => createReadClient({ origin: "http://synthetic.invalid", fetchImpl() {} }), /invalid_origin/);
  assert.throws(() => createReadClient({ origin: SYNTHETIC_ORIGIN + "/path", fetchImpl() {} }), /invalid_origin/);
  await assert.rejects(api.page("unknown", station, product), /invalid_page_kind/);
  await assert.rejects(api.page("movements", "../other", product), /invalid_station/);
  await assert.rejects(api.page("movements", station, product, 0, 101), /invalid_page_query/);
  await assert.rejects(api.page("movements", station, product, -1, 1), /invalid_page_query/);
});

test("scope, ordering, cursor and lifecycle fail closed", async () => {
  const api = client();
  const page = await api.page("movements", station, product, 0, 1);
  assert.throws(() => validatePage({ ...page, tenant: "tenant-b" }, "movements", station, product, 0, 1),
    /scope_mismatch/);
  assert.throws(() => validatePage({ ...page, next_cursor: 99 }, "movements", station, product, 0, 1),
    /invalid_cursor/);
  assert.throws(() => validatePage({ ...page, items: [{ ...page.items[0], id: 0 }] },
    "movements", station, product, 0, 1), /invalid_fact_id/);
  assert.throws(() => validatePage({ ...page, items: [{ ...page.items[0], product: "petrol" }] },
    "movements", station, product, 0, 1), /scope_mismatch/);
  const shifts = await api.page("shifts", station, product, 0, 1);
  assert.throws(() => validatePage({ ...shifts, items: [{ ...shifts.items[0],
    approval: { ...shifts.items[0].approval, close_id: 99 } }] },
    "shifts", station, product, 0, 1), /scope_mismatch/);
  assert.throws(() => validatePage({ ...shifts, items: [{ ...shifts.items[0], state: "OPEN" }] },
    "shifts", station, product, 0, 1), /invalid_lifecycle/);
  assert.equal(milliLitres("1.125"), 1125);
  assert.equal(milliLitres("-1.000", true), -1000);
  assert.equal(paise("-10.00", true), -1000);
  assert.throws(() => milliLitres("-1.000"), /invalid_quantity/);
  assert.throws(() => paise("1.0"), /invalid_money/);
});

test("cross-response tenant mismatch and HTTP/content errors expose no facts", async () => {
  const transport = createSyntheticReadTransport(fixture);
  const mismatch = createReadClient({ origin: SYNTHETIC_ORIGIN, fetchImpl: async (url, options) => {
    const response = await transport(url, options);
    if (!url.includes("/stock/")) return response;
    const value = await response.json();
    return json({ ...value, tenant: "other-tenant" });
  } });
  await assert.rejects(loadPreview(mismatch, station, product, { movements: 0, shifts: 0 }, 1),
    /scope_mismatch/);
  for (const [status, expected] of [[401, "authentication"], [403, "forbidden"], [500, "error"]]) {
    const api = createReadClient({ origin: SYNTHETIC_ORIGIN,
      fetchImpl: async () => json({ secret: "not rendered" }, status) });
    await assert.rejects(loadPreview(api, station, product, { movements: 0, shifts: 0 }, 1),
      (error) => error.message === "read_unavailable" && statusFor(error) === expected);
  }
  const wrongType = createReadClient({ origin: SYNTHETIC_ORIGIN,
    fetchImpl: async () => json({}, 200, "text/html") });
  await assert.rejects(wrongType.balance(station, product), /invalid_content_type/);
});

test("cursor history is independent and rejects invalid movement", () => {
  const initial = initialHistory();
  const moved = moveHistory(initial, "movements", "next", 4);
  assert.deepEqual(cursorsFor(moved), { movements: 4, shifts: 0 });
  const shifted = moveHistory(moved, "shifts", "next", 7);
  assert.deepEqual(cursorsFor(shifted), { movements: 4, shifts: 7 });
  assert.deepEqual(cursorsFor(moveHistory(shifted, "movements", "previous")), { movements: 0, shifts: 7 });
  assert.throws(() => moveHistory(moved, "movements", "next", 4), /invalid_cursor/);
  assert.throws(() => moveHistory(initial, "other", "previous"), /invalid_page_kind/);
});

test("native preview is opt-in, accessible, fail-closed and synthetic only", async () => {
  const app = await readFile(new URL("./App.js", import.meta.url), "utf8");
  const preview = await readFile(new URL("./ReadPreview.js", import.meta.url), "utf8");
  assert.match(app, /Open synthetic read preview/);
  assert.match(preview, /createSyntheticReadTransport\(fixture\)/);
  assert.match(preview, /AbortController/);
  assert.match(preview, /current === generation\.current/);
  assert.match(preview, /data: null/);
  assert.match(preview, /accessibilityLiveRegion="polite"/);
  assert.match(preview, /No network, token storage, commands or deployment/);
  assert.doesNotMatch(preview, /fetch\(|AsyncStorage|SecureStore|Authorization|POST|PUT|DELETE|PATCH/);
});
