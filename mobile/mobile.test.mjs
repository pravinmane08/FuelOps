import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fixture } from "../web/synthetic-data.mjs";
import { initialSelection, selectProduct, selectShift, selectStation, viewFor } from "./selection.mjs";

const read = (name) => readFile(new URL(name, import.meta.url), "utf8");

test("initial scope projects approved synthetic reconciliation", () => {
  const selection = initialSelection(fixture);
  assert.deepEqual(selection, { station: "station-a", product: "diesel", shift: "shift-001" });
  const view = viewFor(fixture, selection);
  assert.equal(view.state, "APPROVED");
  assert.equal(view.balanceMilli, 75125);
  assert.equal(view.close.cashVariancePaise, -1000);
});

test("station and product changes reset dependent scope", () => {
  const initial = initialSelection(fixture);
  const petrol = selectProduct(fixture, initial, "petrol");
  assert.deepEqual(petrol, { station: "station-a", product: "petrol", shift: "shift-002" });
  assert.equal(viewFor(fixture, petrol).state, "OPEN");
  const other = selectStation(fixture, petrol, "station-b");
  assert.deepEqual(other, { station: "station-b", product: "diesel", shift: "shift-001" });
  assert.equal(viewFor(fixture, other).balanceMilli, 40000);
  assert.equal(viewFor(fixture, other).close, null);
  assert.deepEqual(viewFor(fixture, other).movements.map((item) => item.id), ["m-001", "m-002"]);
});

test("invalid or cross-scope selections fail closed", () => {
  const initial = initialSelection(fixture);
  assert.throws(() => selectStation(fixture, initial, "missing"), /station_not_found/);
  assert.throws(() => selectProduct(fixture, initial, "missing"), /product_not_found/);
  assert.throws(() => selectShift(fixture, initial, "shift-002"), /shift_not_found/);
  assert.throws(() => viewFor(fixture, { station: "station-b", product: "petrol", shift: "shift-002" }), /product_not_found/);
  const broken = structuredClone(fixture);
  broken.stations[0].movements[0].quantityMilli = 1;
  assert.throws(() => initialSelection(broken), /negative_stock/);
});

test("Expo viewer is scoped, accessible and offline by contract", async () => {
  const app = await read("./App.js");
  const metro = await read("./metro.config.js");
  const pkg = JSON.parse(await read("./package.json"));
  const config = JSON.parse(await read("./app.json"));
  assert.equal(pkg.main, "expo/AppEntry.js");
  assert.equal(pkg.scripts.start, "expo start --offline");
  assert.ok(pkg.dependencies.expo && pkg.dependencies.react && pkg.dependencies["react-native"]);
  assert.deepEqual(config.expo.platforms, ["android", "ios"]);
  assert.match(metro, /\.\.\/web/);
  assert.match(metro, /sourceExts.*mjs/);
  assert.match(app, /accessibilityRole="radio"/);
  assert.match(app, /accessibilityState=\{\{ selected: active \}\}/);
  assert.match(app, /accessibilityLiveRegion="polite"/);
  assert.match(app, /SYNTHETIC DATA · READ ONLY/);
  assert.match(app, /Not closed/);
  assert.match(app, /Fixture validation failed/);
  assert.match(app, /Authenticated API preview/);
  assert.match(app, /getMobileDashboardConnectivity/);
  assert.match(app, /subscribeMobileConnectivity/);
  assert.match(app, /connectivity === "offline"/);
  assert.match(app, /Device is offline/);
  assert.match(app, /Loading dashboard data/);
  assert.match(app, /Load more movements/);
  assert.match(app, /Load more shifts/);
  assert.doesNotMatch(app, /\bfetch\s*\(|XMLHttpRequest|AsyncStorage|WebSocket|Authorization\s*:/i);
});
