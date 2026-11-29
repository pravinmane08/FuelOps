// In-memory synthetic transport. No network, credentials or production data.
import { project, validateFixture } from "../web/model.mjs";
export const SYNTHETIC_ORIGIN = "https://synthetic.invalid";
function fixed(value, places) {
  const sign = value < 0 ? "-" : "";
  const digits = String(Math.abs(value)).padStart(places + 1, "0");
  return sign + digits.slice(0, -places) + "." + digits.slice(-places);
}
function response(status, value) {
  return {
    ok: status >= 200 && status < 300, status,
    headers: { get: (name) => name.toLowerCase() === "content-type" ? "application/json" : null },
    json: async () => value,
  };
}
export function createSyntheticReadTransport(data) {
  validateFixture(data);
  return async (rawUrl, options) => {
    if (options?.signal?.aborted) throw new Error("aborted");
    const url = new URL(rawUrl);
    if (url.origin !== SYNTHETIC_ORIGIN || options?.method !== "GET" ||
        options.credentials !== "omit" || options.redirect !== "error")
      return response(403, { error: "forbidden" });
    const parts = url.pathname.split("/").filter(Boolean);
    if (parts.length < 4 || parts[0] !== "v1" || parts[1] !== "stations")
      return response(404, { error: "not_found" });
    const station = data.stations.find((item) => item.id === parts[2]);
    if (!station) return response(403, { error: "forbidden" });
    const tenant = data.tenant;
    if (parts[3] === "stock" && parts.length === 5) {
      const product = parts[4];
      const shift = station.shifts.find((item) => item.product === product);
      if (!shift) return response(404, { error: "not_found" });
      const view = project(data, station.id, product, shift.id);
      return response(200, { tenant, station: station.id, product,
        balance_litres: fixed(view.balanceMilli, 3) });
    }
    const kind = parts[3];
    if (parts.length !== 4 || !["movements", "shifts"].includes(kind))
      return response(404, { error: "not_found" });
    const product = url.searchParams.get("product");
    const after = Number(url.searchParams.get("after"));
    const limit = Number(url.searchParams.get("limit"));
    if (!station.products.some((item) => item.id === product) ||
        !Number.isSafeInteger(after) || after < 0 ||
        !Number.isSafeInteger(limit) || limit < 1 || limit > 100)
      return response(400, { error: "invalid_query" });
    const base = { tenant, station: station.id, product };
    let items;
    if (kind === "movements") {
      items = station.movements.map((item, index) => ({
        id: index + 1, ...base, product: item.product, kind: item.kind,
        quantity_litres: fixed(item.quantityMilli, 3),
        reference: item.reference, actor: "synthetic-operator",
      })).filter((item) => item.product === product);
    } else {
      items = station.shifts.map((item, index) => {
        const opened = { id: index + 1, ...base, product: item.product,
          shift_id: item.id, opening_meter_litres: fixed(item.open.openingMeterMilli, 3),
          actor: "synthetic-operator" };
        const view = project(data, station.id, item.product, item.id);
        let close = null;
        let approval = null;
        if (view.close) {
          close = { id: index + 1, ...base, product: item.product, shift_id: item.id,
            opening_meter_litres: opened.opening_meter_litres,
            closing_meter_litres: fixed(item.close.closingMeterMilli, 3),
            meter_volume_litres: fixed(view.close.meterVolumeMilli, 3),
            ledger_dispensed_litres: fixed(view.close.ledgerDispensedMilli, 3),
            volume_variance_litres: fixed(view.close.volumeVarianceMilli, 3),
            rate_rupees_per_litre: fixed(item.close.ratePaisePerLitre, 2),
            expected_rupees: fixed(view.close.expectedPaise, 2),
            collected_rupees: fixed(view.close.collectedPaise, 2),
            cash_variance_rupees: fixed(view.close.cashVariancePaise, 2),
            actor: "synthetic-operator" };
          if (item.approval) approval = { id: index + 1, tenant, station: station.id,
            shift_id: item.id, close_id: close.id, actor: item.approval.actor };
        }
        return { shift_id: item.id, state: view.state, open: opened, close, approval };
      }).filter((item) => item.open.product === product);
    }
    const fact = (item) => kind === "movements" ? item.id : item.open.id;
    const remaining = items.filter((item) => fact(item) > after);
    const visible = remaining.slice(0, limit);
    return response(200, { ...base, limit, items: visible,
      next_cursor: remaining.length > limit ? fact(visible.at(-1)) : null });
  };
}
