import { fixture } from "./synthetic-data.mjs";
import { formatLitres, formatRupees, project, validateFixture } from "./model.mjs";

const byId = (name) => document.getElementById(name);
const set = (name, value) => { byId(name).textContent = value; };

function options(select, items) {
  const previous = select.value;
  select.replaceChildren();
  for (const item of items) {
    const option = document.createElement("option");
    option.value = item.id;
    option.textContent = item.label || item.id;
    select.append(option);
  }
  if (items.some((item) => item.id === previous)) select.value = previous;
}

function selectedStation() {
  return fixture.stations.find((item) => item.id === byId("station").value);
}

function populateProducts() {
  options(byId("product"), selectedStation().products);
}

function populateShifts() {
  const product = byId("product").value;
  options(byId("shift"), selectedStation().shifts.filter((item) => item.product === product));
}

function render() {
  const view = project(fixture, byId("station").value, byId("product").value, byId("shift").value);
  set("scope-status", "Synthetic tenant: " + view.tenant + " · " + view.station.label + " · " + view.product.label);
  set("receipts", formatLitres(view.receiptsMilli));
  set("dispensed", formatLitres(view.dispensedMilli));
  set("balance", formatLitres(view.balanceMilli));
  set("shift-state", view.state);
  set("opening-meter", formatLitres(view.shift.open.openingMeterMilli));
  set("shift-ledger", formatLitres(view.close ? view.close.ledgerDispensedMilli :
    view.movements.filter((item) => item.kind === "DISPENSE" && item.reference === view.shift.id)
      .reduce((total, item) => total + item.quantityMilli, 0)));
  set("meter-volume", view.close ? formatLitres(view.close.meterVolumeMilli) : "Not closed");
  set("volume-variance", view.close ? formatLitres(view.close.volumeVarianceMilli) : "Not closed");
  set("expected-cash", view.close ? formatRupees(view.close.expectedPaise) : "Not closed");
  set("collected-cash", view.close ? formatRupees(view.close.collectedPaise) : "Not closed");
  set("cash-variance", view.close ? formatRupees(view.close.cashVariancePaise) : "Not closed");
  set("approval-actor", view.shift.approval ? view.shift.approval.actor : "Not approved");
  // Never replace the original close or infer approval from correction evidence.
  const correction = view.correction;
  set("correction-status", correction ? "Recorded (separate evidence)" : "No correction recorded");
  for (const [element, value] of [
    ["correction-original", correction && formatRupees(correction.originalCollectedPaise)],
    ["correction-amount", correction && formatRupees(correction.correctedCollectedPaise)],
    ["correction-delta", correction && formatRupees(correction.deltaPaise)],
    ["correction-variance", correction && formatRupees(correction.correctedCashVariancePaise)],
    ["correction-reason", correction && correction.reason],
    ["correction-actor", correction && correction.actor],
    ["correction-time", correction && correction.createdAt],
  ]) set(element, value || "—");
  const body = byId("movements");
  body.replaceChildren();
  for (const movement of view.movements) {
    const row = document.createElement("tr");
    for (const value of [movement.id, movement.kind, formatLitres(movement.quantityMilli), movement.reference]) {
      const cell = document.createElement("td");
      cell.textContent = value;
      row.append(cell);
    }
    body.append(row);
  }
}

try {
  validateFixture(fixture);
  options(byId("station"), fixture.stations);
  populateProducts();
  populateShifts();
  render();
  byId("station").addEventListener("change", () => {
    populateProducts();
    populateShifts();
    render();
  });
  byId("product").addEventListener("change", () => {
    populateShifts();
    render();
  });
  byId("shift").addEventListener("change", render);
} catch (error) {
  set("scope-status", "Dashboard unavailable: " + error.message);
  for (const name of ["station", "product", "shift"]) byId(name).disabled = true;
}
