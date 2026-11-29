"""Synthetic stock movement API v1.

The WSGI adapter requires an authenticated Principal injected by trusted
middleware as environ["fuelops.principal"]. It never trusts identity headers.
This is a reference slice, not a production authentication implementation.
"""
from dataclasses import dataclass
from decimal import Decimal
import json
import re
import sqlite3

IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
QUANTITY = re.compile(r"^(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,3})?$")
ROLES = {
    "viewer": frozenset(("stock:read",)),
    "operator": frozenset(("stock:read", "stock:write")),
    "supervisor": frozenset(("stock:read", "stock:write", "shift:approve")),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS stock_movement (
    id INTEGER PRIMARY KEY,
    tenant TEXT NOT NULL,
    station TEXT NOT NULL,
    product TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('RECEIPT', 'DISPENSE')),
    quantity_milli INTEGER NOT NULL CHECK (quantity_milli > 0),
    reference TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (tenant, station, idempotency_key)
);
CREATE INDEX IF NOT EXISTS stock_movement_scope
    ON stock_movement (tenant, station, product, id);
CREATE TRIGGER IF NOT EXISTS stock_movement_no_update
BEFORE UPDATE ON stock_movement BEGIN
    SELECT RAISE(ABORT, 'stock movements are append-only');
END;
CREATE TRIGGER IF NOT EXISTS stock_movement_no_delete
BEFORE DELETE ON stock_movement BEGIN
    SELECT RAISE(ABORT, 'stock movements are append-only');
END;
"""


@dataclass(frozen=True)
class Principal:
    tenant: str
    actor: str
    role: str
    stations: frozenset


class ApiError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def quantity_milli(value):
    if not isinstance(value, str) or not QUANTITY.fullmatch(value):
        raise ApiError(400, "invalid_quantity")
    milli = int(Decimal(value) * 1000)
    if milli <= 0:
        raise ApiError(400, "invalid_quantity")
    return milli


def litres(milli):
    return format(Decimal(milli) / 1000, ".3f")


def identifier(value, field):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ApiError(400, "invalid_" + field)
    return value


def reference_text(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > 128
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ApiError(400, "invalid_reference")
    return value


def authorize(principal, station, permission):
    if not isinstance(principal, Principal):
        raise ApiError(401, "authentication_required")
    if (not IDENTIFIER.fullmatch(principal.tenant)
            or not IDENTIFIER.fullmatch(principal.actor)):
        raise ApiError(401, "invalid_principal")
    if station not in principal.stations:
        raise ApiError(403, "station_forbidden")
    if permission not in ROLES.get(principal.role, frozenset()):
        raise ApiError(403, "permission_denied")


class StockStore:
    """SQLite reference store. One connection per worker; transactions serialize writes."""

    def __init__(self, connection):
        self.db = connection
        self.db.row_factory = sqlite3.Row
        self.db.isolation_level = None
        self.db.executescript(SCHEMA)

    def balance(self, tenant, station, product):
        row = self.db.execute(
            """SELECT COALESCE(SUM(CASE kind WHEN 'RECEIPT' THEN quantity_milli
                       ELSE -quantity_milli END), 0) AS balance
               FROM stock_movement WHERE tenant=? AND station=? AND product=?""",
            (tenant, station, product),
        ).fetchone()
        return row["balance"]

    def movement(self, principal, station, payload, key):
        if not isinstance(payload, dict) or set(payload) != {
                "product", "kind", "quantity_litres", "reference"}:
            raise ApiError(400, "invalid_payload")
        product = identifier(payload["product"], "product")
        kind = payload["kind"]
        if kind not in ("RECEIPT", "DISPENSE"):
            raise ApiError(400, "invalid_kind")
        qty = quantity_milli(payload["quantity_litres"])
        reference = reference_text(payload["reference"])
        if not isinstance(key, str) or not KEY.fullmatch(key):
            raise ApiError(400, "invalid_idempotency_key")
        tenant, actor = principal.tenant, principal.actor
        self.db.execute("BEGIN IMMEDIATE")
        try:
            prior = self.db.execute(
                """SELECT * FROM stock_movement
                   WHERE tenant=? AND station=? AND idempotency_key=?""",
                (tenant, station, key),
            ).fetchone()
            if prior:
                fingerprint = (prior["product"], prior["kind"], prior["quantity_milli"],
                               prior["reference"], prior["actor"])
                if fingerprint != (product, kind, qty, reference, actor):
                    raise ApiError(409, "idempotency_conflict")
                result = self._result(prior)
                self.db.execute("COMMIT")
                return result, False
            current = self.balance(tenant, station, product)
            if kind == "DISPENSE" and qty > current:
                raise ApiError(409, "insufficient_stock")
            try:
                cursor = self.db.execute(
                    """INSERT INTO stock_movement
                       (tenant, station, product, kind, quantity_milli, reference,
                        idempotency_key, actor) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (tenant, station, product, kind, qty, reference, key, actor),
                )
            except sqlite3.IntegrityError as exc:
                # The shift-close schema installs a database guard. Exact
                # idempotent replays have already returned above.
                if str(exc) == "shift_already_closed":
                    raise ApiError(409, "shift_already_closed") from exc
                raise
            row = self.db.execute(
                "SELECT * FROM stock_movement WHERE id=?", (cursor.lastrowid,)
            ).fetchone()
            result = self._result(row)
            self.db.execute("COMMIT")
            return result, True
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    @staticmethod
    def _result(row):
        return {
            "id": row["id"], "tenant": row["tenant"], "station": row["station"],
            "product": row["product"], "kind": row["kind"],
            "quantity_litres": litres(row["quantity_milli"]),
            "reference": row["reference"], "actor": row["actor"],
            "created_at": row["created_at"],
        }


def json_response(start_response, status, data):
    body = json.dumps(data, separators=(",", ":")).encode("utf-8")
    start_response(status, [("Content-Type", "application/json"),
                            ("Content-Length", str(len(body))),
                            ("Cache-Control", "no-store")])
    return [body]


def read_payload(environ):
    if environ.get("CONTENT_TYPE", "").split(";")[0].strip().lower() != "application/json":
        raise ApiError(415, "application_json_required")
    try:
        length = int(environ.get("CONTENT_LENGTH", ""))
    except (TypeError, ValueError):
        raise ApiError(400, "invalid_content_length")
    if not 0 < length <= 4096:
        raise ApiError(400, "invalid_content_length")
    try:
        raw = environ["wsgi.input"].read(length)
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ApiError(400, "invalid_json")


def application(store):
    """Build a WSGI app for an already-authenticated, trusted principal."""
    def app(environ, start_response):
        try:
            parts = environ.get("PATH_INFO", "").strip("/").split("/")
            if len(parts) not in (4, 5) or parts[:2] != ["v1", "stations"]:
                raise ApiError(404, "not_found")
            station = identifier(parts[2], "station")
            principal = environ.get("fuelops.principal")
            method = environ.get("REQUEST_METHOD", "")
            if len(parts) == 4 and parts[3] == "movements":
                if method != "POST":
                    raise ApiError(405, "method_not_allowed")
                authorize(principal, station, "stock:write")
                result, created = store.movement(
                    principal, station, read_payload(environ),
                    environ.get("HTTP_IDEMPOTENCY_KEY"),
                )
                return json_response(start_response, "201 Created" if created else "200 OK", result)
            if len(parts) == 5 and parts[3] == "stock":
                if method != "GET":
                    raise ApiError(405, "method_not_allowed")
                authorize(principal, station, "stock:read")
                product = identifier(parts[4], "product")
                balance = store.balance(principal.tenant, station, product)
                return json_response(start_response, "200 OK", {
                    "tenant": principal.tenant, "station": station, "product": product,
                    "balance_litres": litres(balance),
                })
            raise ApiError(404, "not_found")
        except ApiError as exc:
            statuses = {400: "400 Bad Request", 401: "401 Unauthorized",
                        403: "403 Forbidden", 404: "404 Not Found",
                        405: "405 Method Not Allowed", 409: "409 Conflict",
                        415: "415 Unsupported Media Type"}
            return json_response(start_response, statuses[exc.status], {"error": exc.code})
    return app
