"""Synthetic, immutable shift-close API built on the stock movement ledger.

A close snapshots meter, cash and matching DISPENSE movements in one
transaction. It is a reference slice, not a production shift lifecycle.
"""
from decimal import Decimal
import re
from lifecycle_api import LifecycleStore

from stock_api import (
    ApiError, KEY, QUANTITY, authorize, identifier, json_response, litres,
    read_payload, application as stock_application,
)

MONEY = re.compile(r"^(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,2})?$")
MAX_SQLITE_INTEGER = 9223372036854775807
SCHEMA = """
CREATE TABLE IF NOT EXISTS shift_close (
    id INTEGER PRIMARY KEY,
    tenant TEXT NOT NULL,
    station TEXT NOT NULL,
    shift_id TEXT NOT NULL,
    product TEXT NOT NULL,
    opening_milli INTEGER NOT NULL CHECK (opening_milli >= 0),
    closing_milli INTEGER NOT NULL CHECK (closing_milli >= opening_milli),
    rate_paise INTEGER NOT NULL CHECK (rate_paise > 0),
    collected_paise INTEGER NOT NULL CHECK (collected_paise >= 0),
    ledger_dispensed_milli INTEGER NOT NULL CHECK (ledger_dispensed_milli >= 0),
    expected_paise INTEGER NOT NULL CHECK (expected_paise >= 0),
    idempotency_key TEXT NOT NULL,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (tenant, station, shift_id),
    UNIQUE (tenant, station, idempotency_key)
);
CREATE TRIGGER IF NOT EXISTS shift_close_no_update
BEFORE UPDATE ON shift_close BEGIN
    SELECT RAISE(ABORT, 'shift closes are append-only');
END;
CREATE TRIGGER IF NOT EXISTS shift_close_no_delete
BEFORE DELETE ON shift_close BEGIN
    SELECT RAISE(ABORT, 'shift closes are append-only');
END;
-- A DISPENSE reference identifies a shift. The close and movement writes
-- share the same SQLite write lock, so this guard also covers races and
-- direct database inserts. Receipts are not shift ledger movements.
CREATE TRIGGER IF NOT EXISTS stock_movement_no_closed_shift
BEFORE INSERT ON stock_movement
WHEN NEW.kind = 'DISPENSE' AND EXISTS (
    SELECT 1 FROM shift_close
    WHERE tenant = NEW.tenant AND station = NEW.station
      AND shift_id = NEW.reference
) BEGIN
    SELECT RAISE(ABORT, 'shift_already_closed');
END;
"""


def nonnegative_scaled(value, pattern, scale, field):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ApiError(400, "invalid_" + field)
    return int(Decimal(value) * scale)


def rupees(paise):
    return format(Decimal(paise) / 100, ".2f")


class ShiftStore:
    """Uses the same connection and write lock as the stock ledger."""

    def __init__(self, stock_store):
        self.db = stock_store.db
        self.db.executescript(SCHEMA)

    def close(self, principal, station, payload, key):
        fields = {"shift_id", "product", "opening_meter_litres",
                  "closing_meter_litres", "rate_rupees_per_litre", "collected_rupees"}
        if not isinstance(payload, dict) or set(payload) != fields:
            raise ApiError(400, "invalid_payload")
        shift_id = identifier(payload["shift_id"], "shift_id")
        product = identifier(payload["product"], "product")
        opening = nonnegative_scaled(payload["opening_meter_litres"], QUANTITY, 1000, "opening_meter")
        closing = nonnegative_scaled(payload["closing_meter_litres"], QUANTITY, 1000, "closing_meter")
        rate = nonnegative_scaled(payload["rate_rupees_per_litre"], MONEY, 100, "rate")
        collected = nonnegative_scaled(payload["collected_rupees"], MONEY, 100, "collected")
        if closing < opening:
            raise ApiError(400, "closing_meter_before_opening")
        if rate == 0:
            raise ApiError(400, "invalid_rate")
        if not isinstance(key, str) or not KEY.fullmatch(key):
            raise ApiError(400, "invalid_idempotency_key")
        # Round half-up to the nearest paise using integer arithmetic.
        expected = ((closing - opening) * rate + 500) // 1000
        if expected > MAX_SQLITE_INTEGER:
            raise ApiError(400, "amount_out_of_range")
        tenant, actor = principal.tenant, principal.actor
        fingerprint = (shift_id, product, opening, closing, rate, collected, actor)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            prior = self.db.execute(
                """SELECT * FROM shift_close
                   WHERE tenant=? AND station=? AND idempotency_key=?""",
                (tenant, station, key),
            ).fetchone()
            if prior:
                previous = (prior["shift_id"], prior["product"], prior["opening_milli"],
                            prior["closing_milli"], prior["rate_paise"],
                            prior["collected_paise"], prior["actor"])
                if previous != fingerprint:
                    raise ApiError(409, "idempotency_conflict")
                result = self._result(prior)
                self.db.execute("COMMIT")
                return result, False
            existing = self.db.execute(
                """SELECT 1 FROM shift_close
                   WHERE tenant=? AND station=? AND shift_id=?""",
                (tenant, station, shift_id),
            ).fetchone()
            if existing:
                raise ApiError(409, "shift_already_closed")
            opened = self.db.execute(
                """SELECT product, opening_milli FROM shift_open
                   WHERE tenant=? AND station=? AND shift_id=?""",
                (tenant, station, shift_id),
            ).fetchone()
            if opened is None:
                raise ApiError(409, "shift_not_open")
            if (opened["product"], opened["opening_milli"]) != (product, opening):
                raise ApiError(409, "shift_open_mismatch")
            row = self.db.execute(
                """SELECT COALESCE(SUM(quantity_milli), 0) AS dispensed
                   FROM stock_movement
                   WHERE tenant=? AND station=? AND product=?
                     AND kind='DISPENSE' AND reference=?""",
                (tenant, station, product, shift_id),
            ).fetchone()
            dispensed = row["dispensed"]
            cursor = self.db.execute(
                """INSERT INTO shift_close
                   (tenant, station, shift_id, product, opening_milli, closing_milli,
                    rate_paise, collected_paise, ledger_dispensed_milli, expected_paise,
                    idempotency_key, actor)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (tenant, station, shift_id, product, opening, closing, rate, collected,
                 dispensed, expected, key, actor),
            )
            result = self._result(self.db.execute(
                "SELECT * FROM shift_close WHERE id=?", (cursor.lastrowid,),
            ).fetchone())
            self.db.execute("COMMIT")
            return result, True
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def get(self, tenant, station, shift_id):
        row = self.db.execute(
            """SELECT * FROM shift_close
               WHERE tenant=? AND station=? AND shift_id=?""",
            (tenant, station, shift_id),
        ).fetchone()
        if row is None:
            raise ApiError(404, "shift_not_found")
        return self._result(row)

    @staticmethod
    def _result(row):
        volume = row["closing_milli"] - row["opening_milli"]
        return {
            "id": row["id"], "tenant": row["tenant"], "station": row["station"],
            "shift_id": row["shift_id"], "product": row["product"],
            "opening_meter_litres": litres(row["opening_milli"]),
            "closing_meter_litres": litres(row["closing_milli"]),
            "meter_volume_litres": litres(volume),
            "ledger_dispensed_litres": litres(row["ledger_dispensed_milli"]),
            "volume_variance_litres": litres(volume - row["ledger_dispensed_milli"]),
            "rate_rupees_per_litre": rupees(row["rate_paise"]),
            "expected_rupees": rupees(row["expected_paise"]),
            "collected_rupees": rupees(row["collected_paise"]),
            "cash_variance_rupees": rupees(row["collected_paise"] - row["expected_paise"]),
            "actor": row["actor"], "created_at": row["created_at"],
        }


def application(stock_store):
    """Compose shift lifecycle and close routes with the stock API."""
    shifts = ShiftStore(stock_store)
    lifecycle = LifecycleStore(stock_store)
    stock_app = stock_application(stock_store)

    def app(environ, start_response):
        parts = environ.get("PATH_INFO", "").strip("/").split("/")
        if (len(parts) not in (5, 6) or parts[:2] != ["v1", "stations"]
                or parts[3] != "shifts"):
            return stock_app(environ, start_response)
        try:
            station = identifier(parts[2], "station")
            principal = environ.get("fuelops.principal")
            method = environ.get("REQUEST_METHOD", "")
            if len(parts) == 6:
                if parts[5] != "lifecycle":
                    raise ApiError(404, "not_found")
                if method != "GET":
                    raise ApiError(405, "method_not_allowed")
                authorize(principal, station, "stock:read")
                shift_id = identifier(parts[4], "shift_id")
                result = lifecycle.get(principal.tenant, station, shift_id)
                close_id = result.pop("close_id")
                result["close"] = (shifts.get(principal.tenant, station, shift_id)
                                   if close_id is not None else None)
                return json_response(start_response, "200 OK", result)
            # Commands are selected by POST; the same strings remain valid
            # shift IDs when read with GET.
            if method == "POST" and parts[4] in ("open", "close", "approve"):
                command = parts[4]
                permission = "shift:approve" if command == "approve" else "stock:write"
                authorize(principal, station, permission)
                payload = read_payload(environ)
                key = environ.get("HTTP_IDEMPOTENCY_KEY")
                if command == "open":
                    result, created = lifecycle.open(principal, station, payload, key)
                elif command == "approve":
                    result, created = lifecycle.approve(principal, station, payload, key)
                else:
                    result, created = shifts.close(principal, station, payload, key)
                return json_response(start_response, "201 Created" if created else "200 OK", result)
            if method != "GET":
                raise ApiError(405, "method_not_allowed")
            authorize(principal, station, "stock:read")
            shift_id = identifier(parts[4], "shift_id")
            return json_response(start_response, "200 OK",
                                 shifts.get(principal.tenant, station, shift_id))
        except ApiError as exc:
            statuses = {400: "400 Bad Request", 401: "401 Unauthorized",
                        403: "403 Forbidden", 404: "404 Not Found",
                        405: "405 Method Not Allowed", 409: "409 Conflict",
                        415: "415 Unsupported Media Type"}
            return json_response(start_response, statuses[exc.status], {"error": exc.code})
    return app
