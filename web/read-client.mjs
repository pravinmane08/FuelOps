// Read-only, same-origin adapter for the synthetic dashboard read contract.
// Authentication belongs to the trusted hosting boundary, never browser storage.
const ID = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;
const DECIMAL = /^-?(?:0|[1-9][0-9]{0,8})\.[0-9]{3}$/;
const MONEY = /^-?(?:0|[1-9][0-9]{0,8})\.[0-9]{2}$/;
const KINDS = new Set(["movements", "shifts"]);
const STATES = new Set(["OPEN", "CLOSED", "APPROVED"]);

function fail(code) { throw new TypeError(code); }
function object(value, code) {
  if (value === null || typeof value !== "object" || Array.isArray(value)) fail(code);
  return value;
}
function id(value, code) {
  if (typeof value !== "string" || !ID.test(value)) fail(code);
  return value;
}
function factId(value) {
  if (!Number.isSafeInteger(value) || value < 1) fail("invalid_fact_id");
  return value;
}
function scope(value, tenant, station, product) {
  object(value, "invalid_fact");
  id(value.tenant, "invalid_tenant");
  if ((tenant !== null && value.tenant !== tenant) ||
      value.station !== station || value.product !== product) fail("scope_mismatch");
  return value.tenant;
}

// The API uses fixed three-decimal litre strings. Convert without floating
// point and reject values that cannot be represented exactly.
export function milliLitres(value, { signed = false } = {}) {
  if (typeof value !== "string" || !DECIMAL.test(value)) fail("invalid_quantity");
  const negative = value.startsWith("-");
  if (negative && !signed) fail("invalid_quantity");
  const digits = (negative ? value.slice(1) : value).replace(".", "");
  const amount = Number(digits);
  if (!Number.isSafeInteger(amount)) fail("invalid_quantity");
  return negative ? -amount : amount;
}

function reference(value) {
  if (typeof value !== "string" || !value.trim() || value.length > 128 ||
      /[\u0000-\u001f\u007f]/.test(value)) fail("invalid_reference");
}
function actor(value) { id(value, "invalid_actor"); }

function movement(value, tenant, station, product) {
  scope(value, tenant, station, product);
  factId(value.id);
  if (value.kind !== "RECEIPT" && value.kind !== "DISPENSE") fail("invalid_kind");
  if (milliLitres(value.quantity_litres) <= 0) fail("invalid_quantity");
  reference(value.reference);
  actor(value.actor);
  return value;
}

function shift(value, tenant, station, product) {
  object(value, "invalid_shift");
  id(value.shift_id, "invalid_shift_id");
  if (!STATES.has(value.state)) fail("invalid_state");
  const opened = object(value.open, "invalid_open");
  scope(opened, tenant, station, product);
  factId(opened.id);
  if (opened.shift_id !== value.shift_id) fail("scope_mismatch");
  milliLitres(opened.opening_meter_litres);
  actor(opened.actor);
  if (value.state === "OPEN") {
    if (value.close !== null || value.approval !== null) fail("invalid_lifecycle");
    return value;
  }
  const closed = object(value.close, "invalid_close");
  scope(closed, tenant, station, product);
  factId(closed.id);
  if (closed.shift_id !== value.shift_id) fail("scope_mismatch");
  for (const field of ["opening_meter_litres", "closing_meter_litres",
    "meter_volume_litres", "ledger_dispensed_litres"]) milliLitres(closed[field]);
  milliLitres(closed.volume_variance_litres, { signed: true });
  if (closed.opening_meter_litres !== opened.opening_meter_litres ||
      milliLitres(closed.closing_meter_litres) < milliLitres(opened.opening_meter_litres))
    fail("invalid_lifecycle");
  for (const field of ["rate_rupees_per_litre", "expected_rupees", "collected_rupees",\n    "cash_variance_rupees"]) {\n    if (typeof closed[field] !== "string" || !MONEY.test(closed[field]) ||\n        (field !== "cash_variance_rupees" && closed[field].startsWith("-"))) fail("invalid_money");\n  }\n  actor(closed.actor);
  if (value.state === "CLOSED") {
    if (value.approval !== null) fail("invalid_lifecycle");
  } else {
    const approved = object(value.approval, "invalid_approval");
    // Approval facts do not contain a product; the close ID and shift scope
    // bind them to the already validated close.
    if (approved.tenant !== tenant || approved.station !== station ||
        approved.shift_id !== value.shift_id || approved.close_id !== closed.id)
      fail("scope_mismatch");
    factId(approved.id);
    actor(approved.actor);
  }
  return value;
}

export function validatePage(value, kind, station, product, after, limit) {
  if (!KINDS.has(kind)) fail("invalid_page_kind");\n  object(value, "invalid_page");
  id(value.tenant, "invalid_tenant");
  if (value.station !== station || value.product !== product || value.limit !== limit ||
      !Array.isArray(value.items) || value.items.length > limit) fail("scope_mismatch");
  let previous = after;
  for (const item of value.items) {
    if (kind === "movements") movement(item, value.tenant, station, product);
    else shift(item, value.tenant, station, product);
    const current = kind === "movements" ? item.id : item.open.id;
    if (current <= previous) fail("invalid_page_order");
    previous = current;
  }
  if (value.next_cursor !== null &&
      (!Number.isSafeInteger(value.next_cursor) || value.next_cursor !== previous ||
       value.items.length !== limit)) fail("invalid_cursor");
  return value;
}

export function createReadClient({ fetchImpl, origin }) {
  if (typeof fetchImpl !== "function") fail("invalid_fetch");
  const base = new URL(origin);
  if (!["http:", "https:"].includes(base.protocol) || base.origin !== origin)
    fail("invalid_origin");

  async function get(path, signal) {
    const url = new URL(path, base);
    if (url.origin !== base.origin) fail("invalid_origin");
    const response = await fetchImpl(url.href, {
      method: "GET", credentials: "same-origin", cache: "no-store",
      redirect: "error", headers: { Accept: "application/json" }, signal,
    });
    if (!response.ok) {
      const error = new Error("read_unavailable");
      error.status = response.status;
      throw error;
    }
    const type = response.headers.get("content-type") || "";
    if (!type.toLowerCase().startsWith("application/json")) fail("invalid_content_type");
    return response.json();
  }

  function route(station, suffix) {
    id(station, "invalid_station");
    return "/v1/stations/" + encodeURIComponent(station) + "/" + suffix;
  }

  return {
    async page(kind, station, product, after = 0, limit = 25, signal) {
      if (!KINDS.has(kind)) fail("invalid_page_kind");
      id(product, "invalid_product");
      if (!Number.isSafeInteger(after) || after < 0 ||
          !Number.isSafeInteger(limit) || limit < 1 || limit > 100) fail("invalid_page_query");
      const query = new URLSearchParams({ product, after: String(after), limit: String(limit) });
      const value = await get(route(station, kind) + "?" + query, signal);
      return validatePage(value, kind, station, product, after, limit);
    },
    async balance(station, product, signal) {
      id(product, "invalid_product");
      const value = await get(route(station, "stock/" + encodeURIComponent(product)), signal);
      object(value, "invalid_balance");
      id(value.tenant, "invalid_tenant");
      if (value.station !== station || value.product !== product) fail("scope_mismatch");
      milliLitres(value.balance_litres);
      return value;
    },
  };
}
