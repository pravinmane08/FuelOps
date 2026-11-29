import { formatLitres } from "./model.mjs";
import { createReadClient, milliLitres } from "./read-client.mjs";

const byId = (id) => document.getElementById(id);
const set = (id, value) => { byId(id).textContent = value; };
const client = createReadClient({ fetchImpl: window.fetch.bind(window), origin: window.location.origin });
let generation = 0;
let controller = null;
let scope = null;
let tenant = null;
let pages = {};

function clearFacts() {
  set("balance", "—");
  byId("movements").replaceChildren();
  byId("shifts").replaceChildren();
  for (const kind of ["movement", "shift"]) {
    byId(kind + "-prev").disabled = true;
    byId(kind + "-next").disabled = true;
  }
}

function row(body, values) {
  const tr = document.createElement("tr");
  for (const value of values) {
    const td = document.createElement("td");
    td.textContent = String(value);
    tr.append(td);
  }
  body.append(tr);
}

function renderPage(kind, page) {
  const body = byId(kind);
  body.replaceChildren();
  if (page.items.length === 0) {
    row(body, ["No facts in this page"]);
  } else if (kind === "movements") {
    for (const item of page.items) {
      row(body, [item.id, item.kind, formatLitres(milliLitres(item.quantity_litres)), item.reference]);
    }
  } else {
    for (const item of page.items) {
      row(body, [
        item.shift_id, item.state, formatLitres(milliLitres(item.open.opening_meter_litres)),
        item.close ? item.close.volume_variance_litres + " L" : "Not closed",
        item.close ? "₹" + item.close.cash_variance_rupees : "Not closed",
      ]);
    }
  }
  const prefix = kind === "movements" ? "movement" : "shift";
  byId(prefix + "-prev").disabled = pages[kind].history.length === 0;
  byId(prefix + "-next").disabled = page.next_cursor === null;
}

function checkTenant(value) {
  if (tenant === null) tenant = value.tenant;
  if (value.tenant !== tenant) throw new TypeError("scope_mismatch");
}

function busy() {
  for (const id of ["movement-prev", "movement-next", "shift-prev", "shift-next"])
    byId(id).disabled = true;
  set("scope-status", "Loading read-only facts…");
}

function unavailable(error) {
  scope = null;
  tenant = null;
  pages = {};
  clearFacts();
  const status = error && error.status;
  set("scope-status", status === 401 ? "Authentication required." :
    status === 403 ? "Scope is not authorized." :
    "Read preview unavailable. No facts are displayed.");
}

async function run(work) {
  const current = ++generation;
  if (controller) controller.abort();
  controller = new AbortController();
  busy();
  try {
    await work(controller.signal, current);
  } catch (error) {
    if (current === generation) unavailable(error);
  }
}

function status() {
  set("scope-status", "Authorized read scope: " + tenant + " · " + scope.station + " · " + scope.product);
}

async function loadScope() {
  const station = byId("station").value;
  const product = byId("product").value;
  const limit = Number(byId("limit").value);
  scope = { station, product, limit };
  tenant = null;
  pages = {
    movements: { after: 0, history: [] },
    shifts: { after: 0, history: [] },
  };
  clearFacts();
  await run(async (signal, current) => {
    const [balance, movements, shifts] = await Promise.all([
      client.balance(station, product, signal),
      client.page("movements", station, product, 0, limit, signal),
      client.page("shifts", station, product, 0, limit, signal),
    ]);
    if (current !== generation) return;
    for (const value of [balance, movements, shifts]) checkTenant(value);
    set("balance", formatLitres(milliLitres(balance.balance_litres)));
    pages.movements.value = movements;
    pages.shifts.value = shifts;
    renderPage("movements", movements);
    renderPage("shifts", shifts);
    status();
  });
}

async function move(kind, direction) {
  if (!scope || !pages[kind]) return;
  const page = pages[kind];
  const after = direction === "next" ? page.value.next_cursor : page.history.at(-1);
  if (after === null || after === undefined) return;
  byId(kind).replaceChildren();
  await run(async (signal, current) => {
    const value = await client.page(kind, scope.station, scope.product, after, scope.limit, signal);
    if (current !== generation) return;
    checkTenant(value);
    if (direction === "next") page.history.push(page.after);
    else page.history.pop();
    page.after = after;
    page.value = value;
    renderPage(kind, value);
    // The other stream's controls were disabled while this request was pending.
    const other = kind === "movements" ? "shifts" : "movements";
    renderPage(other, pages[other].value);
    status();
  });
}

byId("scope-form").addEventListener("submit", (event) => {
  event.preventDefault();
  loadScope();
});
for (const [prefix, kind] of [["movement", "movements"], ["shift", "shifts"]]) {
  byId(prefix + "-prev").addEventListener("click", () => move(kind, "previous"));
  byId(prefix + "-next").addEventListener("click", () => move(kind, "next"));
}
