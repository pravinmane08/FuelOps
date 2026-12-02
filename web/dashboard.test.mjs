import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fixture } from "./synthetic-data.mjs";
import { expectedPaise, project, validateFixture } from "./model.mjs";

test("fixture is valid and approved shift reconciles integer units", () => {
  assert.equal(validateFixture(fixture), fixture);
  const view = project(fixture, "station-a", "diesel", "shift-001");
  assert.equal(view.state, "APPROVED");
  assert.equal(view.receiptsMilli, 100125);
  assert.equal(view.dispensedMilli, 25000);
  assert.equal(view.balanceMilli, 75125);
  assert.deepEqual(view.close, {
    meterVolumeMilli: 25000, ledgerDispensedMilli: 25000, volumeVarianceMilli: 0,
    expectedPaise: 150000, collectedPaise: 149000, cashVariancePaise: -1000,
  });
});

test("station, product and shift selectors do not cross scope", () => {
  const other = project(fixture, "station-b", "diesel", "shift-001");
  assert.equal(other.state, "OPEN");
  assert.equal(other.balanceMilli, 40000);
  assert.equal(other.close, null);
  assert.deepEqual(other.movements.map((item) => item.id), ["m-001", "m-002"]);
  const petrol = project(fixture, "station-a", "petrol", "shift-002");
  assert.equal(petrol.balanceMilli, 80000);
  assert.equal(petrol.state, "OPEN");
  assert.throws(() => project(fixture, "station-b", "petrol", "shift-002"), /product_not_found/);
  assert.throws(() => project(fixture, "station-a", "diesel", "missing"), /shift_not_found/);
  assert.throws(() => project(fixture, "missing", "diesel", "shift-001"), /station_not_found/);
});

test("cash uses half-up rounding and rejects unsafe arithmetic", () => {
  assert.equal(expectedPaise(1, 500), 1);
  assert.equal(expectedPaise(1, 499), 0);
  assert.throws(() => expectedPaise(Number.MAX_SAFE_INTEGER, 2), /unsafe_cash/);
});

test("invalid fixture facts fail closed", () => {
  const changed = structuredClone(fixture);
  changed.stations[0].movements[0].quantityMilli = 1;
  assert.throws(() => validateFixture(changed), /negative_stock/);
  const duplicate = structuredClone(fixture);
  duplicate.stations.push(structuredClone(duplicate.stations[0]));
  assert.throws(() => validateFixture(duplicate), /duplicate_station/);
  const wrongShift = structuredClone(fixture);
  wrongShift.stations[0].movements[1].reference = "shift-002";
  assert.throws(() => validateFixture(wrongShift), /invalid_dispense_shift/);
  const approval = structuredClone(fixture);
  delete approval.stations[0].shifts[0].close;
  assert.throws(() => validateFixture(approval), /approval_without_close/);
  const meter = structuredClone(fixture);
  meter.stations[0].shifts[0].close.closingMeterMilli = 99999;
  assert.throws(() => validateFixture(meter), /invalid_closing_meter/);
});

test("dashboard exposes accessible selectors and remains offline/read-only", async () => {
  const html = await readFile(new URL("./index.html", import.meta.url), "utf8");
  const script = await readFile(new URL("./dashboard.mjs", import.meta.url), "utf8");
  for (const id of ["station", "product", "shift"]) {
    assert.match(html, new RegExp('label for="' + id + '"'));
    assert.match(html, new RegExp('select id="' + id + '"'));
  }
  assert.match(html, /SYNTHETIC DATA/);
  assert.match(html, /aria-live="polite"/);
  assert.doesNotMatch(script, /\bfetch\s*\(|XMLHttpRequest|localStorage|sessionStorage|innerHTML/);
  assert.match(script, /textContent/);
});


test("correction evidence is scoped, separate and preserves the original close", () => {
  const a = project(fixture, "station-a", "diesel", "shift-003");
  const b = project(fixture, "station-b", "diesel", "shift-003");
  assert.equal(a.state, "CLOSED");
  assert.equal(a.close.collectedPaise, 5900);
  assert.equal(a.close.cashVariancePaise, -100);
  assert.equal(a.correction.originalCollectedPaise, 5900);
  assert.equal(a.correction.correctedCollectedPaise, 6000);
  assert.equal(a.correction.deltaPaise, 100);
  assert.equal(a.correction.correctedCashVariancePaise, 0);
  assert.equal(b.correction.deltaPaise, -300);
  assert.equal(b.correction.correctedCashVariancePaise, -500);
  assert.equal(b.correction.actor, "synthetic-supervisor-b");
  assert.equal(project(fixture, "station-a", "diesel", "shift-001").correction, null);
  assert.equal(project(fixture, "station-b", "diesel", "shift-001").correction, null);
});

test("invalid correction evidence fails closed without changing close facts", () => {
  const cases = [
    [s => { delete s.close; }, /correction_without_close/],
    [s => { s.correction.originalCollectedPaise = 1; }, /correction_original_mismatch/],
    [s => { s.correction.correctedCollectedPaise = 5900; }, /unchanged_correction/],
    [s => { s.correction.correctedCollectedPaise = -1; }, /invalid_correction_amount/],
    [s => { s.correction.reason = "free-text"; }, /invalid_correction_reason/],
    [s => { s.correction.actor = "bad!"; }, /invalid_correction_actor/],
    [s => { s.correction.createdAt = "2026-02-30T10:00:00.000Z"; }, /invalid_correction_time/],
  ];
  for (const [change, expected] of cases) {
    const changed = structuredClone(fixture);
    change(changed.stations[0].shifts[2]);
    assert.throws(() => validateFixture(changed), expected);
  }
});

test("correction UI is accessible, read-only and clears absent evidence", async () => {
  const html = await readFile(new URL("./index.html", import.meta.url), "utf8");
  const script = await readFile(new URL("./dashboard.mjs", import.meta.url), "utf8");
  assert.match(html, /aria-labelledby="correction-title"/);
  assert.match(html, /id="correction-status" role="status" aria-live="polite"/);
  for (const id of ["correction-original", "correction-amount", "correction-delta",
                    "correction-variance", "correction-reason", "correction-actor", "correction-time"]) {
    assert.match(html, new RegExp('id="' + id + '"'));
    assert.ok(script.includes('["' + id + '"'));
  }
  assert.match(script, /No correction recorded/);
  assert.doesNotMatch(script, /\bfetch\s*\(|XMLHttpRequest|localStorage|sessionStorage|innerHTML/);
});
