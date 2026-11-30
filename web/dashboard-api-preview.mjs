import { createDashboardReadClient, DashboardReadError } from "./dashboard-read-client.mjs";

const byId = (id) => document.getElementById(id);
const set = (id, value) => { byId(id).textContent = value; };
const state = {
  generation: 0, controller: null, scope: null,
  movementCursor: null, shiftCursor: null, movements: [], shifts: [],
};

const client = createDashboardReadClient({
  fetchImpl: window.fetch.bind(window),
  origin: window.location.origin,
});

function abortCurrent() {
  if (state.controller) state.controller.abort();
  state.controller = null;
}
function clearFacts() {
  set("balance", "—");
  state.movements = [];
  state.shifts = [];
  state.movementCursor = null;
  state.shiftCursor = null;
  byId("movements").replaceChildren();
  const empty = document.createElement("tr");
  const cell = document.createElement("td");
  cell.colSpan = 5;
  cell.textContent = "No page loaded.";
  empty.append(cell);
  byId("movements").append(empty);
  byId("shift").replaceChildren();
  const option = document.createElement("option");
  option.value = "";
  option.textContent = "No shifts loaded.";
  byId("shift").append(option);
  byId("shift").disabled = true;
  byId("more-movements").disabled = true;
  byId("more-shifts").disabled = true;
  for (const id of ["shift-state", "opening-meter", "opening-actor", "meter-volume",
    "ledger-volume", "volume-variance", "expected-cash", "collected-cash",
    "cash-variance", "close-actor", "approval-actor"]) set(id, "—");
  set("movement-status", "No movement page loaded.");
  set("shift-status", "No shift page loaded.");
}
function failureMessage(error) {
  if (error instanceof DashboardReadError && error.status === 401)
    return "Authentication required. No dashboard facts are displayed.";
  if (error instanceof DashboardReadError && error.status === 403)
    return "This station is not authorized. No dashboard facts are displayed.";
  if (error instanceof DashboardReadError && error.status === 503)
    return "Dashboard temporarily unavailable. No facts are displayed.";
  return "Dashboard unavailable. No facts are displayed.";
}
function renderMovements() {
  const body = byId("movements");
  body.replaceChildren();
  if (state.movements.length === 0) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 5;
    cell.textContent = "No movements for this scope.";
    row.append(cell);
    body.append(row);
  } else {
    for (const item of state.movements) {
      const row = document.createElement("tr");
      for (const value of [item.id, item.kind, item.quantity_litres + " L",
        item.reference, item.actor]) {
        const cell = document.createElement("td");
        cell.textContent = String(value);
        row.append(cell);
      }
      body.append(row);
    }
  }
  byId("more-movements").disabled = state.movementCursor === null;
  set("movement-status", state.movements.length + " movement fact(s) loaded.");
}
function renderShift() {
  const selected = state.shifts.find((item) => item.shift_id === byId("shift").value);
  if (!selected) {
    for (const id of ["shift-state", "opening-meter", "opening-actor", "meter-volume",
      "ledger-volume", "volume-variance", "expected-cash", "collected-cash",
      "cash-variance", "close-actor", "approval-actor"]) set(id, "—");
    return;
  }
  set("shift-state", selected.state);
  set("opening-meter", selected.open.opening_meter_litres + " L");
  set("opening-actor", selected.open.actor);
  if (selected.close) {
    set("meter-volume", selected.close.meter_volume_litres + " L");
    set("ledger-volume", selected.close.ledger_dispensed_litres + " L");
    set("volume-variance", selected.close.volume_variance_litres + " L");
    set("expected-cash", "₹" + selected.close.expected_rupees);
    set("collected-cash", "₹" + selected.close.collected_rupees);
    set("cash-variance", "₹" + selected.close.cash_variance_rupees);
    set("close-actor", selected.close.actor);
  } else {
    for (const id of ["meter-volume", "ledger-volume", "volume-variance",
      "expected-cash", "collected-cash", "cash-variance", "close-actor"])
      set(id, "Not closed");
  }
  set("approval-actor", selected.approval ? selected.approval.actor : "Not approved");
}
function renderShiftOptions() {
  const select = byId("shift");
  const previous = select.value;
  select.replaceChildren();
  for (const item of state.shifts) {
    const option = document.createElement("option");
    option.value = item.shift_id;
    option.textContent = item.shift_id + " · " + item.state;
    select.append(option);
  }
  if (state.shifts.length === 0) {
    const option = document.createElement("option");
    option.value = "";
    option.textContent = "No shifts for this scope.";
    select.append(option);
  }
  select.disabled = state.shifts.length === 0;
  if (state.shifts.some((item) => item.shift_id === previous)) select.value = previous;
  else if (state.shifts.length) select.value = state.shifts[0].shift_id;
  renderShift();
  byId("more-shifts").disabled = state.shiftCursor === null;
  set("shift-status", state.shifts.length + " shift(s) loaded.");
}
function appendMovementPage(page) {
  const last = state.movements.length ? state.movements[state.movements.length - 1].id : 0;
  if (page.items.some((item) => item.id <= last)) throw new TypeError("non_monotonic_movement_page");
  state.movements.push(...page.items);
  state.movementCursor = page.next_cursor;
  renderMovements();
}
function appendShiftPage(page) {
  const last = state.shifts.length ? state.shifts[state.shifts.length - 1].open.id : 0;
  if (page.items.some((item) => item.open.id <= last ||
      state.shifts.some((prior) => prior.shift_id === item.shift_id)))
    throw new TypeError("non_monotonic_shift_page");
  state.shifts.push(...page.items);
  state.shiftCursor = page.next_cursor;
  renderShiftOptions();
}

async function loadScope(event) {
  if (event) event.preventDefault();
  const station = byId("station").value.trim();
  const product = byId("product").value.trim();
  state.generation++;
  const current = state.generation;
  abortCurrent();
  state.controller = new AbortController();
  state.scope = { station, product };
  clearFacts();
  set("scope-status", "Loading authorized dashboard facts…");
  try {
    const signal = state.controller.signal;
    const results = await Promise.all([
      client.readBalance(station, product, signal),
      client.readMovements(station, product, { limit: 25, signal }),
      client.readShifts(station, product, { limit: 25, signal }),
    ]);
    if (current !== state.generation) return;
    set("balance", results[0].balance_litres + " L");
    appendMovementPage(results[1]);
    appendShiftPage(results[2]);
    set("scope-status", "Read-only API snapshot loaded for " + station + " · " + product + ".");
  } catch (error) {
    if (current !== state.generation || error.name === "AbortError") return;
    abortCurrent();
    clearFacts();
    set("scope-status", failureMessage(error));
  }
}

async function loadMore(kind) {
  if (!state.scope || !state.controller || state.controller.signal.aborted) return;
  const current = state.generation;
  const signal = state.controller.signal;
  const cursor = kind === "movements" ? state.movementCursor : state.shiftCursor;
  if (cursor === null) return;
  const button = byId(kind === "movements" ? "more-movements" : "more-shifts");
  button.disabled = true;
  set(kind === "movements" ? "movement-status" : "shift-status", "Loading next page…");
  try {
    const page = kind === "movements"
      ? await client.readMovements(state.scope.station, state.scope.product, { after: cursor, limit: 25, signal })
      : await client.readShifts(state.scope.station, state.scope.product, { after: cursor, limit: 25, signal });
    if (current !== state.generation) return;
    if (kind === "movements") appendMovementPage(page);
    else appendShiftPage(page);
  } catch (error) {
    if (current !== state.generation || error.name === "AbortError") return;
    set(kind === "movements" ? "movement-status" : "shift-status",
      "Next page unavailable. Previously loaded facts remain visible.");
    button.disabled = false;
  }
}

byId("scope-form").addEventListener("submit", loadScope);
byId("shift").addEventListener("change", renderShift);
byId("more-movements").addEventListener("click", () => loadMore("movements"));
byId("more-shifts").addEventListener("click", () => loadMore("shifts"));
clearFacts();
