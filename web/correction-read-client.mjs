// Synthetic, read-only correction evidence. Authentication belongs to the
// trusted same-origin hosting boundary; this client never accepts credentials.
const ID = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;
const MONEY = /^-?(?:0|[1-9][0-9]{0,8})\.[0-9]{2}$/;
const REASONS = new Set(["cash_count_error", "entry_error"]);
const KEY = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/;

function fail(code) { throw new TypeError(code); }
function id(value, code) {
  if (typeof value !== "string" || !ID.test(value)) fail(code);
  return value;
}
function factId(value) {
  if (!Number.isSafeInteger(value) || value < 1) fail("invalid_fact_id");
  return value;
}
function paise(value, signed = false) {
  if (typeof value !== "string" || !MONEY.test(value) ||
      (!signed && value.startsWith("-"))) fail("invalid_money");
  const negative = value.startsWith("-");
  const amount = Number((negative ? value.slice(1) : value).replace(".", ""));
  if (!Number.isSafeInteger(amount) || (negative && amount === 0)) fail("invalid_money");
  return negative ? -amount : amount;
}
function utc(value) {
  // SQLite emits milliseconds; PostgreSQL may emit microseconds. Validate the
  // calendar at millisecond precision without silently accepting rollover.
  if (typeof value !== "string" ||
      !/^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[.][0-9]{3,6}Z$/.test(value))
    fail("invalid_time");
  const millis = value.replace(/(\.[0-9]{3})[0-9]{0,3}Z$/, "$1Z");
  if (!Number.isFinite(Date.parse(millis)) || new Date(millis).toISOString() !== millis)
    fail("invalid_time");
  return value;
}

// The operator supplies only the original command's corrected amount and
// allowlisted reason for a read-only comparison. Neither value is transmitted.
// Require the same canonical fixed-point representation as an observed fact.
export function validateOutcomeExpectation(value) {
  if (value === null || typeof value !== "object" || Array.isArray(value))
    fail("invalid_outcome_expectation");
  paise(value.corrected_collected_rupees);
  if (!REASONS.has(value.reason)) fail("invalid_reason");
  return Object.freeze({
    corrected_collected_rupees: value.corrected_collected_rupees,
    reason: value.reason,
  });
}

export function outcomeMatchesExpectation(fact, expected) {
  return fact.corrected_collected_rupees === expected.corrected_collected_rupees &&
    fact.reason === expected.reason;
}

export function validateCorrection(value, station, shift) {
  if (value === null || typeof value !== "object" || Array.isArray(value))
    fail("invalid_correction");
  id(value.tenant, "invalid_tenant");
  if (value.station !== station || value.shift_id !== shift) fail("scope_mismatch");
  factId(value.id);
  // SQLite exposes a close fact ID; PostgreSQL v1 links the close by the
  // tenant/station/shift composite key and has no numeric close ID.
  if (value.close_id !== undefined) factId(value.close_id);
  const original = paise(value.original_collected_rupees);
  const corrected = paise(value.corrected_collected_rupees);
  const delta = paise(value.delta_rupees, true);
  if (original === corrected || corrected - original !== delta) fail("invalid_delta");
  if (!REASONS.has(value.reason)) fail("invalid_reason");
  id(value.actor, "invalid_actor");
  utc(value.created_at);
  return value;
}

export function createCorrectionClient({ fetchImpl, origin }) {
  if (typeof fetchImpl !== "function") fail("invalid_fetch");
  const base = new URL(origin);
  if (!["http:", "https:"].includes(base.protocol) || base.origin !== origin)
    fail("invalid_origin");

  async function get(station, shift, signal, key) {
    id(station, "invalid_station");
    id(shift, "invalid_shift");
    const outcome = key !== undefined;
    const path = "/v1/stations/" + encodeURIComponent(station) +
      "/shifts/" + encodeURIComponent(shift) + "/correction" +
      (outcome ? "/outcome" : "");
    const url = new URL(path, base);
    if (url.origin !== base.origin) fail("invalid_origin");
    const headers = { Accept: "application/json" };
    // The original key is header only, never a URL, stored credential,
    // response field or telemetry dimension. No command is issued here.
    if (outcome) headers["Idempotency-Key"] = key;
    const response = await fetchImpl(url.href, {
      method: "GET", credentials: "same-origin", cache: "no-store",
      redirect: "error", headers, signal,
    });
    const type = response.headers.get("content-type") || "";
    // A missing fact is distinct from a missing route. Only the documented
    // bounded JSON error establishes absence of evidence.
    if (response.status === 404 && type.toLowerCase().startsWith("application/json")) {
      const body = await response.json();
      if (body && body.error === (outcome ? "correction_outcome_not_found" : "correction_not_found"))
        return null;
    }
    if (!response.ok) {
      const error = new Error("correction_unavailable");
      error.status = response.status;
      throw error;
    }
    if (!type.toLowerCase().startsWith("application/json")) fail("invalid_content_type");
    return validateCorrection(await response.json(), station, shift);
  }

  return {
    read: (station, shift, signal) => get(station, shift, signal),
    async outcome(station, shift, key, signal) {
      if (typeof key !== "string" || !KEY.test(key)) fail("invalid_idempotency_key");
      return get(station, shift, signal, key);
    },
  };
}
