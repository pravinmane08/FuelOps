"""Synthetic append-only shift open and approval facts."""
from decimal import Decimal
from stock_api import ApiError, KEY, QUANTITY, identifier, litres

SCHEMA = """
CREATE TABLE IF NOT EXISTS shift_open (
    id INTEGER PRIMARY KEY, tenant TEXT NOT NULL, station TEXT NOT NULL,
    shift_id TEXT NOT NULL, product TEXT NOT NULL,
    opening_milli INTEGER NOT NULL CHECK (opening_milli >= 0),
    idempotency_key TEXT NOT NULL, actor TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (tenant, station, shift_id),
    UNIQUE (tenant, station, idempotency_key)
);
CREATE TABLE IF NOT EXISTS shift_approval (
    id INTEGER PRIMARY KEY, tenant TEXT NOT NULL, station TEXT NOT NULL,
    shift_id TEXT NOT NULL, close_id INTEGER NOT NULL,
    idempotency_key TEXT NOT NULL, actor TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (tenant, station, shift_id),
    UNIQUE (tenant, station, idempotency_key)
);
CREATE TRIGGER IF NOT EXISTS shift_open_no_update
BEFORE UPDATE ON shift_open BEGIN
    SELECT RAISE(ABORT, 'shift opens are append-only');
END;
CREATE TRIGGER IF NOT EXISTS shift_open_no_delete
BEFORE DELETE ON shift_open BEGIN
    SELECT RAISE(ABORT, 'shift opens are append-only');
END;
CREATE TRIGGER IF NOT EXISTS shift_approval_no_update
BEFORE UPDATE ON shift_approval BEGIN
    SELECT RAISE(ABORT, 'shift approvals are append-only');
END;
CREATE TRIGGER IF NOT EXISTS shift_approval_no_delete
BEFORE DELETE ON shift_approval BEGIN
    SELECT RAISE(ABORT, 'shift approvals are append-only');
END;
CREATE TRIGGER IF NOT EXISTS shift_close_requires_open
BEFORE INSERT ON shift_close
WHEN NOT EXISTS (
    SELECT 1 FROM shift_open
    WHERE tenant=NEW.tenant AND station=NEW.station AND shift_id=NEW.shift_id
      AND product=NEW.product AND opening_milli=NEW.opening_milli
) BEGIN
    SELECT RAISE(ABORT, 'shift_open_required');
END;
CREATE TRIGGER IF NOT EXISTS shift_approval_requires_close
BEFORE INSERT ON shift_approval
WHEN NOT EXISTS (
    SELECT 1 FROM shift_close
    WHERE id=NEW.close_id AND tenant=NEW.tenant AND station=NEW.station
      AND shift_id=NEW.shift_id
) BEGIN
    SELECT RAISE(ABORT, 'shift_close_required');
END;
"""

def _key(value):
    if not isinstance(value, str) or not KEY.fullmatch(value):
        raise ApiError(400, "invalid_idempotency_key")
    return value

def _opening(value):
    if not isinstance(value, str) or not QUANTITY.fullmatch(value):
        raise ApiError(400, "invalid_opening_meter")
    return int(Decimal(value) * 1000)

class LifecycleStore:
    """Uses the stock/close connection and SQLite write lock."""
    def __init__(self, stock_store):
        self.db = stock_store.db
        self.db.executescript(SCHEMA)

    @staticmethod
    def open_result(row):
        return {
            "id": row["id"], "tenant": row["tenant"], "station": row["station"],
            "shift_id": row["shift_id"], "product": row["product"],
            "opening_meter_litres": litres(row["opening_milli"]),
            "actor": row["actor"], "created_at": row["created_at"],
        }

    @staticmethod
    def approval_result(row):
        return {
            "id": row["id"], "tenant": row["tenant"], "station": row["station"],
            "shift_id": row["shift_id"], "close_id": row["close_id"],
            "actor": row["actor"], "created_at": row["created_at"],
        }

    def open(self, principal, station, payload, key):
        if not isinstance(payload, dict) or set(payload) != {
                "shift_id", "product", "opening_meter_litres"}:
            raise ApiError(400, "invalid_payload")
        shift_id = identifier(payload["shift_id"], "shift_id")
        product = identifier(payload["product"], "product")
        opening = _opening(payload["opening_meter_litres"])
        key = _key(key)
        tenant, actor = principal.tenant, principal.actor
        self.db.execute("BEGIN IMMEDIATE")
        try:
            prior = self.db.execute(
                """SELECT * FROM shift_open
                   WHERE tenant=? AND station=? AND idempotency_key=?""",
                (tenant, station, key),
            ).fetchone()
            if prior:
                if (prior["shift_id"], prior["product"], prior["opening_milli"],
                        prior["actor"]) != (shift_id, product, opening, actor):
                    raise ApiError(409, "idempotency_conflict")
                result = self.open_result(prior)
                self.db.execute("COMMIT")
                return result, False
            if self.db.execute(
                "SELECT 1 FROM shift_open WHERE tenant=? AND station=? AND shift_id=?",
                (tenant, station, shift_id),
            ).fetchone():
                raise ApiError(409, "shift_already_open")
            cursor = self.db.execute(
                """INSERT INTO shift_open
                   (tenant, station, shift_id, product, opening_milli,
                    idempotency_key, actor) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (tenant, station, shift_id, product, opening, key, actor),
            )
            result = self.open_result(self.db.execute(
                "SELECT * FROM shift_open WHERE id=?", (cursor.lastrowid,),
            ).fetchone())
            self.db.execute("COMMIT")
            return result, True
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def approve(self, principal, station, payload, key):
        if not isinstance(payload, dict) or set(payload) != {"shift_id"}:
            raise ApiError(400, "invalid_payload")
        shift_id = identifier(payload["shift_id"], "shift_id")
        key = _key(key)
        tenant, actor = principal.tenant, principal.actor
        self.db.execute("BEGIN IMMEDIATE")
        try:
            prior = self.db.execute(
                """SELECT * FROM shift_approval
                   WHERE tenant=? AND station=? AND idempotency_key=?""",
                (tenant, station, key),
            ).fetchone()
            if prior:
                if (prior["shift_id"], prior["actor"]) != (shift_id, actor):
                    raise ApiError(409, "idempotency_conflict")
                result = self.approval_result(prior)
                self.db.execute("COMMIT")
                return result, False
            if self.db.execute(
                "SELECT 1 FROM shift_approval WHERE tenant=? AND station=? AND shift_id=?",
                (tenant, station, shift_id),
            ).fetchone():
                raise ApiError(409, "shift_already_approved")
            close = self.db.execute(
                "SELECT id FROM shift_close WHERE tenant=? AND station=? AND shift_id=?",
                (tenant, station, shift_id),
            ).fetchone()
            if close is None:
                raise ApiError(409, "shift_not_closed")
            cursor = self.db.execute(
                """INSERT INTO shift_approval
                   (tenant, station, shift_id, close_id, idempotency_key, actor)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (tenant, station, shift_id, close["id"], key, actor),
            )
            result = self.approval_result(self.db.execute(
                "SELECT * FROM shift_approval WHERE id=?", (cursor.lastrowid,),
            ).fetchone())
            self.db.execute("COMMIT")
            return result, True
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def get(self, tenant, station, shift_id):
        opened = self.db.execute(
            "SELECT * FROM shift_open WHERE tenant=? AND station=? AND shift_id=?",
            (tenant, station, shift_id),
        ).fetchone()
        if opened is None:
            raise ApiError(404, "shift_not_found")
        closed = self.db.execute(
            "SELECT id FROM shift_close WHERE tenant=? AND station=? AND shift_id=?",
            (tenant, station, shift_id),
        ).fetchone()
        approved = self.db.execute(
            "SELECT * FROM shift_approval WHERE tenant=? AND station=? AND shift_id=?",
            (tenant, station, shift_id),
        ).fetchone()
        return {
            "shift_id": shift_id,
            "state": "APPROVED" if approved else "CLOSED" if closed else "OPEN",
            "open": self.open_result(opened),
            "close_id": closed["id"] if closed else None,
            "approval": self.approval_result(approved) if approved else None,
        }
