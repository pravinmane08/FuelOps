// Pure scope transitions for the offline Expo viewer. Never carry a product or
// shift across a station change without validating it in the new scope.
import { project, validateFixture } from "../web/model.mjs";

function firstScope(station, product = station.products[0]) {
  const shift = station.shifts.find((item) => item.product === product.id);
  if (!shift) throw new TypeError("shift_not_found");
  return { station: station.id, product: product.id, shift: shift.id };
}

export function initialSelection(data) {
  validateFixture(data);
  return firstScope(data.stations[0]);
}

export function viewFor(data, selection) {
  if (!selection || typeof selection !== "object") throw new TypeError("invalid_selection");
  return project(data, selection.station, selection.product, selection.shift);
}

export function selectStation(data, selection, stationId) {
  validateFixture(data);
  const station = data.stations.find((item) => item.id === stationId);
  if (!station) throw new TypeError("station_not_found");
  return firstScope(station);
}

export function selectProduct(data, selection, productId) {
  const current = viewFor(data, selection);
  const product = current.station.products.find((item) => item.id === productId);
  if (!product) throw new TypeError("product_not_found");
  return firstScope(current.station, product);
}

export function selectShift(data, selection, shiftId) {
  const next = { ...selection, shift: shiftId };
  viewFor(data, next);
  return next;
}
