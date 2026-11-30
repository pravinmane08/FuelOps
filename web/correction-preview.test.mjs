import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import {
  createCorrectionClient, outcomeMatchesExpectation, validateCorrection,
  validateOutcomeExpectation,
} from "./correction-read-client.mjs";
import { createCorrectionPreview } from "./correction-preview.mjs";

const expected = { corrected_collected_rupees: "60.00", reason: "cash_count_error" };

const fact = {
  id: 1, close_id: 7, tenant: "synthetic-tenant", station: "station-a",
  shift_id: "shift-003", original_collected_rupees: "59.00",
  corrected_collected_rupees: "60.00", delta_rupees: "1.00",
  reason: "cash_count_error", actor: "synthetic-supervisor",
  created_at: "2026-11-29T10:00:00.123Z",
};
function response(status, body, type = "application/json") {
  return {
    status, ok: status >= 200 && status < 300,
    headers: { get: () => type }, json: async () => body,
  };
}
function clientWith(handler) {
  return createCorrectionClient({ fetchImpl: handler, origin: "https://synthetic.invalid" });
}

test("GET-only same-origin correction read validates the complete fact", async () => {
  let request;
  const client = clientWith(async (url, options) => {
    request = { url, options };
    return response(200, fact);
  });
  assert.deepEqual(await client.read("station-a", "shift-003"), fact);
  assert.equal(request.url, "https://synthetic.invalid/v1/stations/station-a/shifts/shift-003/correction");
  assert.equal(request.options.method, "GET");
  assert.equal(request.options.credentials, "same-origin");
  assert.equal(request.options.redirect, "error");
  assert.equal(request.options.cache, "no-store");
  assert.equal(request.options.headers.Authorization, undefined);
  assert.equal(request.options.body, undefined);
  assert.throws(() => createCorrectionClient({ fetchImpl: async () => {}, origin: "https://x.invalid/path" }), /invalid_origin/);
  await assert.rejects(client.read("../other", "shift-003"), /invalid_station/);
  await assert.rejects(client.read("station-a", "bad!"), /invalid_shift/);
});

test("scope, amounts, identity, reason and UTC time fail closed", () => {
  const changes = [
    [{ station: "station-b" }, /scope_mismatch/],
    [{ shift_id: "shift-other" }, /scope_mismatch/],
    [{ tenant: "" }, /invalid_tenant/],
    [{ id: 0 }, /invalid_fact_id/],
    [{ close_id: 0 }, /invalid_fact_id/],
    [{ corrected_collected_rupees: "59.00", delta_rupees: "0.00" }, /invalid_delta/],
    [{ delta_rupees: "-1.00" }, /invalid_delta/],
    [{ corrected_collected_rupees: "-1.00" }, /invalid_money/],
    [{ original_collected_rupees: "59.0" }, /invalid_money/],
    [{ delta_rupees: "-0.00" }, /invalid_money/],
    [{ reason: "free-text" }, /invalid_reason/],
    [{ actor: "bad!" }, /invalid_actor/],
    [{ created_at: "2026-02-30T10:00:00.123Z" }, /invalid_time/],
    [{ created_at: "2026-11-29T10:00:00.123+00:00" }, /invalid_time/],
  ];
  for (const [change, expected] of changes)
    assert.throws(() => validateCorrection({ ...fact, ...change }, "station-a", "shift-003"), expected);
  const { close_id, ...postgresFact } = fact;
  assert.equal(validateCorrection(postgresFact, "station-a", "shift-003"), postgresFact);
  assert.equal(validateCorrection({ ...fact, corrected_collected_rupees: "56.00",
    delta_rupees: "-3.00", created_at: "2026-11-29T10:00:00.123456Z" },
    "station-a", "shift-003").delta_rupees, "-3.00");
});

test("only the documented 404 means no correction; other failures are not absence", async () => {
  for (const [status, body] of [[404, { error: "not_found" }], [401, {}], [403, {}], [503, {}]]) {
    const client = clientWith(async () => response(status, body));
    await assert.rejects(client.read("station-a", "shift-003"), (error) => error.status === status);
  }
  const absent = clientWith(async () => response(404, { error: "correction_not_found" }));
  assert.equal(await absent.read("station-a", "shift-003"), null);
  const wrongType = clientWith(async () => response(200, fact, "text/html"));
  await assert.rejects(wrongType.read("station-a", "shift-003"), /invalid_content_type/);
});

test("preview clears stale evidence and distinguishes empty, auth and error states", async () => {
  const events = [];
  const view = {
    clear: () => events.push(["clear"]),
    render: (value) => events.push(["render", value.shift_id]),
    status: (value) => events.push(["status", value]),
  };
  let resolveOld;
  const client = {
    read: (station, shift, signal) => {
      if (shift === "old") return new Promise((resolve) => { resolveOld = resolve; });
      if (shift === "empty") return Promise.resolve(null);
      if (shift === "denied") return Promise.reject(Object.assign(new Error(), { status: 403 }));
      if (shift === "login") return Promise.reject(Object.assign(new Error(), { status: 401 }));
      if (shift === "broken") return Promise.reject(new Error("secret"));
      return Promise.resolve({ ...fact, shift_id: shift });
    },
  };
  const preview = createCorrectionPreview(client, view);
  const old = preview.load("station-a", "old");
  await preview.load("station-a", "new");
  resolveOld({ ...fact, shift_id: "old" });
  await old;
  assert.deepEqual(events.filter(([kind]) => kind === "render"), [["render", "new"]]);
  preview.invalidate();
  assert.deepEqual(events.slice(-2), [["clear"], ["status", "Select a scope to read evidence."]]);
  await preview.load("station-a", "empty");
  await preview.load("station-a", "denied");
  await preview.load("station-a", "login");
  await preview.load("station-a", "broken");
  const statuses = events.filter(([kind]) => kind === "status").map(([, value]) => value);
  for (const expected of ["No correction recorded.", "Scope is not authorized.",
    "Authentication required.", "Correction preview unavailable. No evidence is displayed."])
    assert.ok(statuses.includes(expected));
  assert.ok(!JSON.stringify(events).includes("secret"));
});

test("preview is accessible, read-only and has no credential or command surface", async () => {
  const html = await readFile(new URL("./correction-preview.html", import.meta.url), "utf8");
  const script = await readFile(new URL("./correction-preview.mjs", import.meta.url), "utf8");
  assert.match(html, /id="preview-status" role="status" aria-live="polite"/);
  assert.match(html, /label for="preview-station"/);
  assert.match(html, /label for="preview-shift"/);
  for (const field of ["tenant", "station", "shift", "fact", "close", "original", "corrected",
    "delta", "reason", "actor", "time"]) assert.ok(html.includes('id="evidence-' + field + '"'));
  assert.doesNotMatch(html + script, /localStorage|sessionStorage|innerHTML|method="post"/i);
  assert.match(script, /textContent/);
});

test("outcome lookup uses only the original key header and distinguishes not observed", async () => {
  let request;
  const client = clientWith(async (url, options) => {
    request = { url, options };
    return response(200, fact);
  });
  const signal = new AbortController().signal;
  assert.deepEqual(await client.outcome("station-a", "shift-003", "fix:1_2.3", signal), fact);
  assert.equal(request.url, "https://synthetic.invalid/v1/stations/station-a/shifts/shift-003/correction/outcome");
  assert.equal(request.options.method, "GET");
  assert.equal(request.options.headers["Idempotency-Key"], "fix:1_2.3");
  assert.equal(request.options.headers.Authorization, undefined);
  assert.equal(request.options.signal, signal);
  assert.equal(request.options.body, undefined);
  assert.ok(!request.url.includes("fix:1_2.3"));
  for (const key of ["", "../bad", "a b", "x".repeat(129), null, undefined])
    await assert.rejects(client.outcome("station-a", "shift-003", key), /invalid_idempotency_key/);
  const absent = clientWith(async () => response(404, { error: "correction_outcome_not_found" }));
  assert.equal(await absent.outcome("station-a", "shift-003", "fix-1"), null);
  for (const [status, body] of [[404, { error: "correction_not_found" }],
    [400, {}], [401, {}], [403, {}], [409, {}], [503, {}]]) {
    const failed = clientWith(async () => response(status, body));
    await assert.rejects(failed.outcome("station-a", "shift-003", "fix-1"),
      (error) => error.status === status);
  }
  const malformed = clientWith(async () => response(200, { ...fact, actor: "bad!" }));
  await assert.rejects(malformed.outcome("station-a", "shift-003", "fix-1"), /invalid_actor/);
});

test("outcome expectation is canonical, local and matches amount and reason", () => {
  const snapshot = validateOutcomeExpectation(expected);
  assert.deepEqual(snapshot, expected);
  assert.ok(Object.isFrozen(snapshot));
  assert.equal(outcomeMatchesExpectation(fact, snapshot), true);
  assert.equal(outcomeMatchesExpectation({ ...fact, corrected_collected_rupees: "61.00" }, snapshot), false);
  assert.equal(outcomeMatchesExpectation({ ...fact, reason: "entry_error" }, snapshot), false);
  for (const amount of ["60", "60.0", "-1.00", "01.00", "1e2", "1000000000.00"])
    assert.throws(() => validateOutcomeExpectation({ ...expected, corrected_collected_rupees: amount }), /invalid_money/);
  assert.throws(() => validateOutcomeExpectation({ ...expected, reason: "free-text" }), /invalid_reason/);
  assert.throws(() => validateOutcomeExpectation(undefined), /invalid_outcome_expectation/);
});

test("outcome observation is read-only, fail-closed and stale-safe", async () => {
  const events = [];
  let resolveOld;
  const view = {
    clear: () => events.push(["clear"]),
    render: (value) => events.push(["render", value.id]),
    status: (value) => events.push(["status", value]),
  };
  const client = {
    read: async () => fact,
    outcome: (_station, _shift, key) => {
      if (key === "old") return new Promise((resolve) => { resolveOld = resolve; });
      if (key === "absent") return Promise.resolve(null);
      if (key === "conflict") return Promise.reject(Object.assign(new Error("secret"), { status: 409 }));
      return Promise.resolve(fact);
    },
  };
  const preview = createCorrectionPreview(client, view);
  const old = preview.load("station-a", "shift-003", "old", expected);
  await preview.load("station-a", "shift-003", "fix-1", expected);
  resolveOld({ ...fact, id: 99 });
  await old;
  assert.deepEqual(events.filter(([kind]) => kind === "render"), [["render", 1]]);
  await preview.load("station-a", "shift-003", "absent", expected);
  await preview.load("station-a", "shift-003", "conflict", expected);
  const before = events.filter(([kind]) => kind === "render").length;
  await preview.load("station-a", "shift-003", "fix-1", { ...expected, corrected_collected_rupees: "61.00" });
  await preview.load("station-a", "shift-003", "fix-1", { ...expected, reason: "entry_error" });
  assert.equal(events.filter(([kind]) => kind === "render").length, before);
  await preview.load("station-a", "shift-003", "fix-1", { ...expected, corrected_collected_rupees: "60" });
  assert.ok(events.some(([kind, value]) => kind === "status" &&
    value === "Outcome not observed. Commit remains unknown."));
  assert.ok(events.some(([kind, value]) => kind === "status" &&
    value === "Committed correction matches intended command (read-only)."));
  assert.ok(events.some(([kind, value]) => kind === "status" &&
    value === "Committed correction differs from intended command. No evidence is displayed."));
  assert.ok(events.some(([kind, value]) => kind === "status" &&
    value === "Correction preview unavailable. No evidence is displayed."));
  assert.ok(events.some(([kind, value]) => kind === "status" &&
    value === "Outcome key conflicts with this scope or actor."));
  assert.ok(!JSON.stringify(events).includes("secret"));
  const html = await readFile(new URL("./correction-preview.html", import.meta.url), "utf8");
  const keyTag = html.match(/<input id="outcome-key"[^>]*>/)[0];
  assert.match(keyTag, /type="password"/);
  assert.match(keyTag, /autocomplete="off"/);
  assert.doesNotMatch(keyTag, /name=/);
  assert.match(html, /id="outcome-form"/);
  for (const id of ["outcome-corrected", "outcome-reason"]) {
    const start = html.indexOf('id="' + id + '"');
    const tag = html.slice(start, html.indexOf(">", start));
    assert.ok(start >= 0);
    assert.match(tag, /required/);
    assert.doesNotMatch(tag, /name=/);
  }
});
