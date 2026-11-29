// Pure, scoped dashboard projection. All quantities are integer milli-litres
// and paise, matching the synthetic backend reference contract.
const ID = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;

function fail(code) {
  throw new TypeError(code);
}

function object(value, code) {
  if (value === null || typeof value !== "object" || Array.isArray(value)) fail(code);
  return value;
}

function id(value, code) {
  if (typeof value !== "string" || !ID.test(value)) fail(code);
  return value;
}

function label(value, code) {
  if (typeof value !== "string" || !value.trim() || value.length > 80 || /[\u0000-\u001f\u007f]/.test(value)) fail(code);
  return value;
}

function integer(value, minimum, code) {
  if (!Number.isSafeInteger(value) || value < minimum) fail(code);
  return value;
}

function array(value, code, nonempty = false) {
  if (!Array.isArray(value) || (nonempty && value.length === 0)) fail(code);
  return value;
}

function unique(items, code) {
  const ids = new Set();
  for (const item of items) {
    if (ids.has(item.id)) fail(code);
    ids.add(item.id);
  }
  return ids;
}

function add(a, b, code) {
  const result = a + b;
  if (!Number.isSafeInteger(result)) fail(code);
  return result;
}

export function expectedPaise(volumeMilli, ratePaisePerLitre) {
  integer(volumeMilli, 0, "invalid_volume");
  integer(ratePaisePerLitre, 1, "invalid_rate");
  const numerator = volumeMilli * ratePaisePerLitre;
  if (!Number.isSafeInteger(numerator) || !Number.isSafeInteger(numerator + 500)) fail("unsafe_cash");
  return Math.floor((numerator + 500) / 1000);
}

// Correction evidence is separate from the immutable close and approval.
// It is a read-only fixture projection, not a command or accounting policy.
function validateCorrection(shift) {
  if (shift.correction == null) return;
  const correction = object(shift.correction, "invalid_correction");
  if (shift.close == null) fail("correction_without_close");
  id(correction.id, "invalid_correction_id");
  const original = integer(correction.originalCollectedPaise, 0, "invalid_correction_original");
  const corrected = integer(correction.correctedCollectedPaise, 0, "invalid_correction_amount");
  if (original !== shift.close.collectedPaise) fail("correction_original_mismatch");
  if (corrected === original) fail("unchanged_correction");
  if (!["cash_count_error", "entry_error"].includes(correction.reason)) fail("invalid_correction_reason");
  id(correction.actor, "invalid_correction_actor");
  if (typeof correction.createdAt !== "string" ||
      !/^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[.][0-9]{3}Z$/.test(correction.createdAt) ||
      !Number.isFinite(Date.parse(correction.createdAt)) ||
      new Date(correction.createdAt).toISOString() !== correction.createdAt) fail("invalid_correction_time");
}

export function validateFixture(data) {
  object(data, "invalid_fixture");
  id(data.tenant, "invalid_tenant");
  const stations = array(data.stations, "invalid_stations", true);
  for (const station of stations) {
    object(station, "invalid_station");
    id(station.id, "invalid_station_id");
    label(station.label, "invalid_station_label");
    const products = array(station.products, "invalid_products", true);
    for (const product of products) {
      object(product, "invalid_product");
      id(product.id, "invalid_product_id");
      label(product.label, "invalid_product_label");
    }
    const productIds = unique(products, "duplicate_product");
    const shifts = array(station.shifts, "invalid_shifts", true);
    for (const shift of shifts) {
      object(shift, "invalid_shift");
      id(shift.id, "invalid_shift_id");
      if (!productIds.has(shift.product)) fail("unknown_shift_product");
      object(shift.open, "invalid_open");
      integer(shift.open.openingMeterMilli, 0, "invalid_opening_meter");
      if (shift.close != null) {
        object(shift.close, "invalid_close");
        const closing = integer(shift.close.closingMeterMilli, 0, "invalid_closing_meter");
        if (closing < shift.open.openingMeterMilli) fail("invalid_closing_meter");
        integer(shift.close.collectedPaise, 0, "invalid_collected");
        expectedPaise(closing - shift.open.openingMeterMilli, shift.close.ratePaisePerLitre);
      }
      validateCorrection(shift);
      if (shift.approval != null) {
        if (shift.close == null) fail("approval_without_close");
        object(shift.approval, "invalid_approval");
        id(shift.approval.actor, "invalid_approval_actor");
      }
    }
    unique(shifts, "duplicate_shift");
    for (const productId of productIds) {
      if (!shifts.some((shift) => shift.product === productId)) fail("product_without_shift");
    }
    const movements = array(station.movements, "invalid_movements");
    const balances = new Map([...productIds].map((productId) => [productId, 0]));
    for (const movement of movements) {
      object(movement, "invalid_movement");
      id(movement.id, "invalid_movement_id");
      if (!productIds.has(movement.product)) fail("unknown_movement_product");
      id(movement.reference, "invalid_reference");
      const qty = integer(movement.quantityMilli, 1, "invalid_quantity");
      if (movement.kind !== "RECEIPT" && movement.kind !== "DISPENSE") fail("invalid_kind");
      if (movement.kind === "DISPENSE") {
        const shift = shifts.find((item) => item.id === movement.reference);
        if (!shift || shift.product !== movement.product) fail("invalid_dispense_shift");
      }
      const delta = movement.kind === "RECEIPT" ? qty : -qty;
      const balance = add(balances.get(movement.product), delta, "unsafe_balance");
      if (balance < 0) fail("negative_stock");
      balances.set(movement.product, balance);
    }
    unique(movements, "duplicate_movement");
  }
  unique(stations, "duplicate_station");
  return data;
}

export function project(data, stationId, productId, shiftId) {
  validateFixture(data);
  const station = data.stations.find((item) => item.id === stationId);
  if (!station) fail("station_not_found");
  const product = station.products.find((item) => item.id === productId);
  if (!product) fail("product_not_found");
  const shift = station.shifts.find((item) => item.id === shiftId && item.product === productId);
  if (!shift) fail("shift_not_found");
  const movements = station.movements.filter((item) => item.product === productId);
  let receiptsMilli = 0;
  let dispensedMilli = 0;
  let shiftDispensedMilli = 0;
  for (const movement of movements) {
    if (movement.kind === "RECEIPT") {
      receiptsMilli = add(receiptsMilli, movement.quantityMilli, "unsafe_total");
    } else {
      dispensedMilli = add(dispensedMilli, movement.quantityMilli, "unsafe_total");
      if (movement.reference === shiftId) {
        shiftDispensedMilli = add(shiftDispensedMilli, movement.quantityMilli, "unsafe_total");
      }
    }
  }
  let close = null;
  if (shift.close != null) {
    const meterVolumeMilli = shift.close.closingMeterMilli - shift.open.openingMeterMilli;
    const expected = expectedPaise(meterVolumeMilli, shift.close.ratePaisePerLitre);
    close = {
      meterVolumeMilli,
      ledgerDispensedMilli: shiftDispensedMilli,
      volumeVarianceMilli: meterVolumeMilli - shiftDispensedMilli,
      expectedPaise: expected,
      collectedPaise: shift.close.collectedPaise,
      cashVariancePaise: shift.close.collectedPaise - expected,
    };
  }
  const correction = shift.correction == null ? null : {
    id: shift.correction.id,
    originalCollectedPaise: shift.correction.originalCollectedPaise,
    correctedCollectedPaise: shift.correction.correctedCollectedPaise,
    deltaPaise: shift.correction.correctedCollectedPaise - shift.correction.originalCollectedPaise,
    correctedCashVariancePaise: shift.correction.correctedCollectedPaise - close.expectedPaise,
    reason: shift.correction.reason, actor: shift.correction.actor,
    createdAt: shift.correction.createdAt,
  };
  return {
    tenant: data.tenant, station, product, shift, movements, correction,
    state: shift.approval != null ? "APPROVED" : close ? "CLOSED" : "OPEN",
    receiptsMilli, dispensedMilli, balanceMilli: receiptsMilli - dispensedMilli, close,
  };
}

const litreFormat = new Intl.NumberFormat("en-IN", { minimumFractionDigits: 3, maximumFractionDigits: 3 });
const rupeeFormat = new Intl.NumberFormat("en-IN", {
  style: "currency", currency: "INR", minimumFractionDigits: 2, maximumFractionDigits: 2,
});

export function formatLitres(milli) {
  integer(milli, Number.MIN_SAFE_INTEGER, "invalid_display_quantity");
  return litreFormat.format(milli / 1000) + " L";
}

export function formatRupees(paise) {
  integer(paise, Number.MIN_SAFE_INTEGER, "invalid_display_cash");
  return rupeeFormat.format(paise / 100);
}
