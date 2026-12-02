const ID = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;
const LITRES = /^(?:0|[1-9][0-9]{0,8})\.[0-9]{3}$/;
const SIGNED_LITRES = /^-?(?:0|[1-9][0-9]{0,8})\.[0-9]{3}$/;
const MONEY = /^(?:0|[1-9][0-9]{0,8})\.[0-9]{2}$/;
const SIGNED_MONEY = /^-?(?:0|[1-9][0-9]{0,8})\.[0-9]{2}$/;

function fail(code) { throw new TypeError(code); }
function object(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
function identifier(value, code) {
  if (typeof value !== "string" || !ID.test(value)) fail(code);
  return value;
}
function factId(value, code) {
  if (!Number.isSafeInteger(value) || value < 1) fail(code);
  return value;
}
function litres(value, code, allowZero = true, signed = false) {
  const pattern = signed ? SIGNED_LITRES : LITRES;
  if (typeof value !== "string" || !pattern.test(value) ||
      (!allowZero && (value === "0.000" || value === "-0.000"))) fail(code);
  return value;
}
function money(value, code, signed = false) {
  const pattern = signed ? SIGNED_MONEY : MONEY;
  if (typeof value !== "string" || !pattern.test(value) ||
      (value.startsWith("-") && value.slice(1) === "0.00")) fail(code);
  return value;
}
function scoped(value, scope, code) {
  if (!object(value) || !ID.test(value.tenant || "") ||
      value.station !== scope.station || value.product !== scope.product ||
      (scope.tenant !== undefined && value.tenant !== scope.tenant)) fail(code);
}

export class DashboardReadError extends Error {
  constructor(status) {
    super("dashboard_read_unavailable");
    this.name = "DashboardReadError";
    this.status = status;
  }
}

export function validateBalance(value, scope) {
  scoped(value, scope, "invalid_balance_scope");
  litres(value.balance_litres, "invalid_balance");
  return value;
}

function validatePage(value, scope, limit, after, code) {
  scoped(value, scope, code + "_scope");
  if (value.limit !== limit || !Array.isArray(value.items) || value.items.length > limit)
    fail(code + "_shape");
  const cursor = value.next_cursor;
  if (cursor !== null && (!Number.isSafeInteger(cursor) || cursor < 1 ||
      cursor <= after || value.items.length !== limit)) fail(code + "_cursor");
  return cursor;
}

export function validateMovementPage(value, scope, limit, after = 0) {
  const cursor = validatePage(value, scope, limit, after, "invalid_movement_page");
  let previous = after;
  for (const item of value.items) {
    if (!object(item)) fail("invalid_movement");
    factId(item.id, "invalid_movement_id");
    if (item.id <= previous) fail("invalid_movement_order");
    if (item.tenant !== value.tenant || item.station !== scope.station ||
        item.product !== scope.product || !["RECEIPT", "DISPENSE"].includes(item.kind))
      fail("invalid_movement_scope");
    litres(item.quantity_litres, "invalid_movement_quantity", false);
    if (typeof item.reference !== "string" || !item.reference.length ||
        item.reference.length > 128 || /[\u0000-\u001f\u007f]/.test(item.reference))
      fail("invalid_movement_reference");
    identifier(item.actor, "invalid_movement_actor");
    previous = item.id;
  }
  if (cursor !== null && cursor !== previous) fail("invalid_movement_cursor");
  return value;
}

export function validateShiftPage(value, scope, limit, after = 0) {
  const cursor = validatePage(value, scope, limit, after, "invalid_shift_page");
  let previous = after;
  for (const item of value.items) {
    if (!object(item)) fail("invalid_shift");
    identifier(item.shift_id, "invalid_shift_id");
    if (!["OPEN", "CLOSED", "APPROVED"].includes(item.state) ||
        !object(item.open) || item.open.tenant !== value.tenant ||
        item.open.station !== scope.station || item.open.product !== scope.product ||
        item.open.shift_id !== item.shift_id) fail("invalid_shift_scope");
    factId(item.open.id, "invalid_shift_open_id");
    if (item.open.id <= previous) fail("invalid_shift_order");
    litres(item.open.opening_meter_litres, "invalid_opening_meter");
    identifier(item.open.actor, "invalid_open_actor");
    if (item.close !== null) {
      if (!object(item.close) || item.close.tenant !== value.tenant ||
          item.close.station !== scope.station || item.close.product !== scope.product ||
          item.close.shift_id !== item.shift_id) fail("invalid_shift_close_scope");
      litres(item.close.opening_meter_litres, "invalid_close_opening");
      litres(item.close.closing_meter_litres, "invalid_closing_meter");
      litres(item.close.meter_volume_litres, "invalid_meter_volume");
      litres(item.close.ledger_dispensed_litres, "invalid_ledger_volume");
      litres(item.close.volume_variance_litres, "invalid_volume_variance", true, true);
      money(item.close.rate_rupees_per_litre, "invalid_rate");
      money(item.close.expected_rupees, "invalid_expected_cash");
      money(item.close.collected_rupees, "invalid_collected_cash");
      money(item.close.cash_variance_rupees, "invalid_cash_variance", true);
      identifier(item.close.actor, "invalid_close_actor");
    }
    if (item.approval !== null) {
      if (!object(item.approval) || item.approval.tenant !== value.tenant ||
          item.approval.station !== scope.station || item.approval.shift_id !== item.shift_id)
        fail("invalid_approval_scope");
      identifier(item.approval.actor, "invalid_approval_actor");
    }
    if ((item.state === "OPEN" && (item.close !== null || item.approval !== null)) ||
        (item.state === "CLOSED" && (item.close === null || item.approval !== null)) ||
        (item.state === "APPROVED" && (item.close === null || item.approval === null)))
      fail("invalid_shift_state");
    previous = item.open.id;
  }
  if (cursor !== null && cursor !== previous) fail("invalid_shift_cursor");
  return value;
}

export function createDashboardReadClient({ fetchImpl, origin }) {
  if (typeof fetchImpl !== "function") fail("invalid_fetch");
  let base;
  try { base = new URL(origin); } catch { fail("invalid_origin"); }
  if (!["http:", "https:"].includes(base.protocol) || base.origin !== origin)
    fail("invalid_origin");
  const observedTenants = new Map();

  function observeTenant(scope, tenant) {
    identifier(tenant, "invalid_tenant");
    const key = scope.station + "\u0000" + scope.product;
    const previous = observedTenants.get(key);
    if (previous !== undefined && previous !== tenant) fail("tenant_scope_changed");
    observedTenants.set(key, tenant);
  }

  async function get(path, query, signal) {
    const url = new URL(path, base);
    if (url.origin !== base.origin) fail("invalid_origin");
    if (query) url.search = new URLSearchParams(query).toString();
    const response = await fetchImpl(url.href, {
      method: "GET",
      credentials: "same-origin",
      cache: "no-store",
      redirect: "error",
      headers: { Accept: "application/json" },
      signal,
    });
    if (!response || typeof response.ok !== "boolean") fail("invalid_response");
    if (!response.ok) throw new DashboardReadError(response.status);
    const contentType = response.headers && response.headers.get("content-type") || "";
    if (!contentType.toLowerCase().startsWith("application/json")) fail("invalid_content_type");
    try { return await response.json(); } catch { fail("invalid_json"); }
  }

  function scope(station, product) {
    return { station: identifier(station, "invalid_station"),
      product: identifier(product, "invalid_product") };
  }
  function pageArgs(after, limit) {
    if (!Number.isSafeInteger(after) || after < 0) fail("invalid_cursor");
    if (!Number.isInteger(limit) || limit < 1 || limit > 100) fail("invalid_limit");
    return { after: String(after), limit: String(limit) };
  }

  return Object.freeze({
    async readBalance(station, product, signal) {
      const selected = scope(station, product);
      const value = await get("/v1/stations/" + encodeURIComponent(selected.station) +
        "/stock/" + encodeURIComponent(selected.product), null, signal);
      validateBalance(value, selected);
      observeTenant(selected, value.tenant);
      return value;
    },
    async readMovements(station, product, options = {}) {
      const selected = scope(station, product);
      const after = options.after === undefined ? 0 : options.after;
      const limit = options.limit === undefined ? 25 : options.limit;
      const value = await get("/v1/stations/" + encodeURIComponent(selected.station) +
        "/movements", { product: selected.product, ...pageArgs(after, limit) }, options.signal);
      validateMovementPage(value, selected, limit, after);
      observeTenant(selected, value.tenant);
      return value;
    },
    async readShifts(station, product, options = {}) {
      const selected = scope(station, product);
      const after = options.after === undefined ? 0 : options.after;
      const limit = options.limit === undefined ? 25 : options.limit;
      const value = await get("/v1/stations/" + encodeURIComponent(selected.station) +
        "/shifts", { product: selected.product, ...pageArgs(after, limit) }, options.signal);
      validateShiftPage(value, selected, limit, after);
      observeTenant(selected, value.tenant);
      return value;
    },
  });
}
