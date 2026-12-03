// Native read contract. Transport is injected; this module never obtains,
// stores or attaches credentials and never issues a command.
const ID = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;
const LITRES = /^-?(?:0|[1-9][0-9]{0,8})\.[0-9]{3}$/;
const MONEY = /^-?(?:0|[1-9][0-9]{0,8})\.[0-9]{2}$/;
const KINDS = new Set(["movements", "shifts"]);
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
}
function scaled(value, pattern, signed, code) {
  if (typeof value !== "string" || !pattern.test(value) ||
      (!signed && value.startsWith("-"))) fail(code);
  const negative = value.startsWith("-");
  const amount = Number((negative ? value.slice(1) : value).replace(".", ""));
  if (!Number.isSafeInteger(amount)) fail(code);
  return negative ? -amount : amount;
}
export const milliLitres = (value, signed = false) =>
  scaled(value, LITRES, signed, "invalid_quantity");
export const paise = (value, signed = false) =>
  scaled(value, MONEY, signed, "invalid_money");
function movement(value, tenant, station, product) {
  scope(value, tenant, station, product);
  factId(value.id);
  if (!["RECEIPT", "DISPENSE"].includes(value.kind) || milliLitres(value.quantity_litres) <= 0)
    fail("invalid_movement");
  if (typeof value.reference !== "string" || !value.reference.trim() ||
      value.reference.length > 128 || /[\u0000-\u001f\u007f]/.test(value.reference))
    fail("invalid_reference");
  id(value.actor, "invalid_actor");
}
function shift(value, tenant, station, product) {
  object(value, "invalid_shift");
  id(value.shift_id, "invalid_shift_id");
  if (!["OPEN", "CLOSED", "APPROVED"].includes(value.state)) fail("invalid_state");
  const opened = object(value.open, "invalid_open");
  scope(opened, tenant, station, product);
  factId(opened.id);
  if (opened.shift_id !== value.shift_id) fail("scope_mismatch");
  milliLitres(opened.opening_meter_litres);
  id(opened.actor, "invalid_actor");
  if (value.state === "OPEN") {
    if (value.close !== null || value.approval !== null) fail("invalid_lifecycle");
    return;
  }
  const closed = object(value.close, "invalid_close");
  scope(closed, tenant, station, product);
  factId(closed.id);
  if (closed.shift_id !== value.shift_id ||
      closed.opening_meter_litres !== opened.opening_meter_litres ||
      milliLitres(closed.closing_meter_litres) < milliLitres(opened.opening_meter_litres))
    fail("invalid_lifecycle");
  for (const field of ["meter_volume_litres", "ledger_dispensed_litres"]) milliLitres(closed[field]);
  milliLitres(closed.volume_variance_litres, true);
  for (const field of ["rate_rupees_per_litre", "expected_rupees", "collected_rupees"]) paise(closed[field]);
  paise(closed.cash_variance_rupees, true);
  id(closed.actor, "invalid_actor");
  if (value.state === "CLOSED") {
    if (value.approval !== null) fail("invalid_lifecycle");
  } else {
    const approval = object(value.approval, "invalid_approval");
    if (approval.tenant !== tenant || approval.station !== station ||
        approval.shift_id !== value.shift_id || approval.close_id !== closed.id)
      fail("scope_mismatch");
    factId(approval.id);
    id(approval.actor, "invalid_actor");
  }
}
export function validatePage(value, kind, station, product, after, limit) {
  if (!KINDS.has(kind)) fail("invalid_page_kind");
  object(value, "invalid_page");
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
  if (base.protocol !== "https:" || base.origin !== origin) fail("invalid_origin");
  async function get(path, signal) {
    const url = new URL(path, base);
    if (url.origin !== base.origin) fail("invalid_origin");
    const response = await fetchImpl(url.href, {
      method: "GET", credentials: "omit", cache: "no-store",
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
      return validatePage(await get(route(station, kind) + "?" + query, signal),
        kind, station, product, after, limit);
    },
    async balance(station, product, signal) {
      id(product, "invalid_product");
      const value = object(await get(route(station, "stock/" + encodeURIComponent(product)), signal),
        "invalid_balance");
      id(value.tenant, "invalid_tenant");
      if (value.station !== station || value.product !== product) fail("scope_mismatch");
      milliLitres(value.balance_litres);
      return value;
    },
  };
}
// Never infer a complete balance from a partial movement page. No facts are
// returned until all three responses agree on the verified tenant and scope.
export async function loadPreview(client, station, product, cursors, limit, signal) {
  const [balance, movements, shifts] = await Promise.all([
    client.balance(station, product, signal),
    client.page("movements", station, product, cursors.movements, limit, signal),
    client.page("shifts", station, product, cursors.shifts, limit, signal),
  ]);
  if (balance.tenant !== movements.tenant || balance.tenant !== shifts.tenant)
    fail("scope_mismatch");
  return { balance, movements, shifts };
}
export const initialHistory = () => ({ movements: [0], shifts: [0] });
export const cursorsFor = (history) => ({
  movements: history.movements.at(-1), shifts: history.shifts.at(-1),
});
export function moveHistory(history, kind, direction, nextCursor) {
  if (!KINDS.has(kind)) fail("invalid_page_kind");
  const stack = history[kind];
  if (direction === "previous")
    return stack.length > 1 ? { ...history, [kind]: stack.slice(0, -1) } : history;
  if (direction !== "next" || !Number.isSafeInteger(nextCursor) ||
      nextCursor <= stack.at(-1)) fail("invalid_cursor");
  return { ...history, [kind]: [...stack, nextCursor] };
}
export function statusFor(error) {
  if (error?.status === 401) return "authentication";
  if (error?.status === 403) return "forbidden";
  return "error";
}
