"""Synthetic append-only cash correction for a closed, unapproved shift.

A correction never edits the close, reopens a shift, changes stock or replaces
approval. Compose inside verified identity and outside request telemetry.
"""
from shift_api import MONEY, nonnegative_scaled, rupees
from lifecycle_api import _key
from dashboard_read_api import application as dashboard_application
from stock_api import ApiError, authorize, identifier, json_response, read_payload

REASONS = frozenset(("cash_count_error", "entry_error"))
SCHEMA = """
CREATE TABLE IF NOT EXISTS shift_cash_correction (
    id INTEGER PRIMARY KEY,
    tenant TEXT NOT NULL, station TEXT NOT NULL, shift_id TEXT NOT NULL,
    close_id INTEGER NOT NULL,
    original_paise INTEGER NOT NULL CHECK (original_paise >= 0),
    corrected_paise INTEGER NOT NULL CHECK (
        corrected_paise >= 0 AND corrected_paise <> original_paise
    ),
    reason TEXT NOT NULL CHECK (reason IN ('cash_count_error', 'entry_error')),
    idempotency_key TEXT NOT NULL, actor TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (tenant, station, shift_id),
    UNIQUE (tenant, station, idempotency_key)
);
CREATE TRIGGER IF NOT EXISTS shift_cash_correction_no_update
BEFORE UPDATE ON shift_cash_correction BEGIN
    SELECT RAISE(ABORT, 'shift cash corrections are append-only');
END;
CREATE TRIGGER IF NOT EXISTS shift_cash_correction_no_delete
BEFORE DELETE ON shift_cash_correction BEGIN
    SELECT RAISE(ABORT, 'shift cash corrections are append-only');
END;
CREATE TRIGGER IF NOT EXISTS shift_cash_correction_requires_close
BEFORE INSERT ON shift_cash_correction
WHEN NOT EXISTS (
    SELECT 1 FROM shift_close
    WHERE id=NEW.close_id AND tenant=NEW.tenant AND station=NEW.station
      AND shift_id=NEW.shift_id AND collected_paise=NEW.original_paise
) BEGIN
    SELECT RAISE(ABORT, 'shift_close_required');
END;
CREATE TRIGGER IF NOT EXISTS shift_cash_correction_before_approval
BEFORE INSERT ON shift_cash_correction
WHEN EXISTS (
    SELECT 1 FROM shift_approval
    WHERE tenant=NEW.tenant AND station=NEW.station AND shift_id=NEW.shift_id
) BEGIN
    SELECT RAISE(ABORT, 'shift_already_approved');
END;
"""


class CorrectionStore:
    """One correction per close, serialized with approval by the write lock."""

    def __init__(self, stock_store):
        self.db = stock_store.db
        # The dashboard composition creates close and approval schemas first.
        self.db.executescript(SCHEMA)

    @staticmethod
    def _result(row):
        return {
            "id": row["id"], "tenant": row["tenant"], "station": row["station"],
            "shift_id": row["shift_id"], "close_id": row["close_id"],
            "original_collected_rupees": rupees(row["original_paise"]),
            "corrected_collected_rupees": rupees(row["corrected_paise"]),
            "delta_rupees": rupees(row["corrected_paise"] - row["original_paise"]),
            "reason": row["reason"], "actor": row["actor"],
            "created_at": row["created_at"],
        }

    def correct(self, principal, station, payload, key):
        if not isinstance(payload, dict) or set(payload) != {
                "shift_id", "corrected_collected_rupees", "reason"}:
            raise ApiError(400, "invalid_payload")
        shift_id = identifier(payload["shift_id"], "shift_id")
        corrected = nonnegative_scaled(
            payload["corrected_collected_rupees"], MONEY, 100, "corrected_collected",
        )
        reason = payload["reason"]
        if not isinstance(reason, str) or reason not in REASONS:
            raise ApiError(400, "invalid_reason")
        key = _key(key)
        tenant, actor = principal.tenant, principal.actor
        self.db.execute("BEGIN IMMEDIATE")
        try:
            prior = self.db.execute(
                """SELECT * FROM shift_cash_correction
                   WHERE tenant=? AND station=? AND idempotency_key=?""",
                (tenant, station, key),
            ).fetchone()
            if prior:
                if (prior["shift_id"], prior["corrected_paise"], prior["reason"],
                        prior["actor"]) != (shift_id, corrected, reason, actor):
                    raise ApiError(409, "idempotency_conflict")
                result = self._result(prior)
                self.db.execute("COMMIT")
                return result, False
            close = self.db.execute(
                """SELECT id, collected_paise FROM shift_close
                   WHERE tenant=? AND station=? AND shift_id=?""",
                (tenant, station, shift_id),
            ).fetchone()
            if close is None:
                raise ApiError(409, "shift_not_closed")
            if self.db.execute(
                """SELECT 1 FROM shift_approval
                   WHERE tenant=? AND station=? AND shift_id=?""",
                (tenant, station, shift_id),
            ).fetchone():
                raise ApiError(409, "shift_already_approved")
            if self.db.execute(
                """SELECT 1 FROM shift_cash_correction
                   WHERE tenant=? AND station=? AND shift_id=?""",
                (tenant, station, shift_id),
            ).fetchone():
                raise ApiError(409, "shift_already_corrected")
            if corrected == close["collected_paise"]:
                raise ApiError(400, "unchanged_cash")
            cursor = self.db.execute(
                """INSERT INTO shift_cash_correction
                   (tenant, station, shift_id, close_id, original_paise,
                    corrected_paise, reason, idempotency_key, actor)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (tenant, station, shift_id, close["id"], close["collected_paise"],
                 corrected, reason, key, actor),
            )
            result = self._result(self.db.execute(
                "SELECT * FROM shift_cash_correction WHERE id=?", (cursor.lastrowid,),
            ).fetchone())
            self.db.execute("COMMIT")
            return result, True
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def get(self, tenant, station, shift_id):
        row = self.db.execute(
            """SELECT * FROM shift_cash_correction
               WHERE tenant=? AND station=? AND shift_id=?""",
            (tenant, station, shift_id),
        ).fetchone()
        if row is None:
            raise ApiError(404, "correction_not_found")
        return self._result(row)


def application(stock_store):
    """Add correction routes while preserving dashboard and command routes."""
    existing = dashboard_application(stock_store)
    corrections = CorrectionStore(stock_store)

    def app(environ, start_response):
        parts = environ.get("PATH_INFO", "").strip("/").split("/")
        is_command = (len(parts) == 5 and parts[:2] == ["v1", "stations"]
                      and parts[3:] == ["shifts", "correct"]
                      and environ.get("REQUEST_METHOD") == "POST")
        is_read = (len(parts) == 6 and parts[:2] == ["v1", "stations"]
                   and parts[3] == "shifts" and parts[5] == "correction")
        if not is_command and not is_read:
            return existing(environ, start_response)
        try:
            station = identifier(parts[2], "station")
            principal = environ.get("fuelops.principal")
            method = environ.get("REQUEST_METHOD", "")
            if is_command:
                authorize(principal, station, "shift:approve")
                result, created = corrections.correct(
                    principal, station, read_payload(environ),
                    environ.get("HTTP_IDEMPOTENCY_KEY"),
                )
                return json_response(
                    start_response, "201 Created" if created else "200 OK", result,
                )
            if method != "GET":
                raise ApiError(405, "method_not_allowed")
            authorize(principal, station, "stock:read")
            shift_id = identifier(parts[4], "shift_id")
            return json_response(
                start_response, "200 OK", corrections.get(principal.tenant, station, shift_id),
            )
        except ApiError as exc:
            statuses = {400: "400 Bad Request", 401: "401 Unauthorized",
                        403: "403 Forbidden", 404: "404 Not Found",
                        405: "405 Method Not Allowed", 409: "409 Conflict",
                        415: "415 Unsupported Media Type"}
            return json_response(start_response, statuses[exc.status], {"error": exc.code})

    return app
