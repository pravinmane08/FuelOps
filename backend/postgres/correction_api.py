"""Synthetic PostgreSQL correction command adapter.

Compose inside verified identity and outside request telemetry. The caller owns
one psycopg connection per worker, with an isolated, trusted search_path and
READ COMMITTED isolation. This module never opens a connection or selects a
production database. Apply migrations before constructing the adapter.
"""
from shift_api import MONEY, nonnegative_scaled, rupees
from shift_correction_api import REASONS
from lifecycle_api import _key
from postgres.transaction_retry import run_command_transaction
from stock_api import (
    ApiError, authorize, identifier, json_response, read_payload,
)


class PostgresCorrectionStore:
    """One append-only correction per close, serialized by the station lock."""

    def __init__(self, connection):
        self.db = connection

    @staticmethod
    def _result(row):
        (fact_id, tenant, station, shift_id, close_id, original, corrected,
         reason, actor, created_at) = row
        return {
            "id": fact_id, "tenant": tenant, "station": station,
            "shift_id": shift_id, "close_id": close_id,
            "original_collected_rupees": rupees(original),
            "corrected_collected_rupees": rupees(corrected),
            "delta_rupees": rupees(corrected - original),
            "reason": reason, "actor": actor,
            "created_at": created_at.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        }

    @staticmethod
    def _validate(payload, key):
        if not isinstance(payload, dict) or set(payload) != {
                "shift_id", "corrected_collected_rupees", "reason"}:
            raise ApiError(400, "invalid_payload")
        shift_id = identifier(payload["shift_id"], "shift_id")
        corrected = nonnegative_scaled(
            payload["corrected_collected_rupees"], MONEY, 100,
            "corrected_collected",
        )
        reason = payload["reason"]
        if not isinstance(reason, str) or reason not in REASONS:
            raise ApiError(400, "invalid_reason")
        return shift_id, corrected, reason, _key(key)

    def correct(self, principal, station, payload, key):
        shift_id, corrected, reason, key = self._validate(payload, key)
        tenant, actor = principal.tenant, principal.actor
        # The same transaction-scoped station lock is used by close, approval
        # and correction triggers. Take it before checking replay or lifecycle
        # state so a waiting command observes the committed predecessor.
        def command():
            self.db.execute(
                "SELECT fuelops_lock_station(%s, %s)", (tenant, station),
            )
            prior = self.db.execute(
                """SELECT c.id, c.tenant, c.station, c.shift_id, s.id, c.original_paise,
                          c.corrected_paise, c.reason, c.actor, c.created_at
                     FROM fuelops_shift_cash_correction c
                     JOIN fuelops_shift_close s USING (tenant, station, shift_id)
                    WHERE c.tenant = %s AND c.station = %s AND c.idempotency_key = %s""",
                (tenant, station, key),
            ).fetchone()
            if prior:
                if (prior[3], prior[6], prior[7], prior[8]) != (
                        shift_id, corrected, reason, actor):
                    raise ApiError(409, "idempotency_conflict")
                return self._result(prior), False
            close = self.db.execute(
                """SELECT id, collected_paise FROM fuelops_shift_close
                    WHERE tenant = %s AND station = %s AND shift_id = %s""",
                (tenant, station, shift_id),
            ).fetchone()
            if close is None:
                raise ApiError(409, "shift_not_closed")
            if self.db.execute(
                """SELECT 1 FROM fuelops_shift_approval
                    WHERE tenant = %s AND station = %s AND shift_id = %s""",
                (tenant, station, shift_id),
            ).fetchone():
                raise ApiError(409, "shift_already_approved")
            if self.db.execute(
                """SELECT 1 FROM fuelops_shift_cash_correction
                    WHERE tenant = %s AND station = %s AND shift_id = %s""",
                (tenant, station, shift_id),
            ).fetchone():
                raise ApiError(409, "shift_already_corrected")
            close_id, original = close
            if corrected == original:
                raise ApiError(400, "unchanged_cash")
            row = self.db.execute(
                """INSERT INTO fuelops_shift_cash_correction
                   (tenant, station, shift_id, original_paise, corrected_paise,
                    reason, actor, idempotency_key)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   RETURNING id, tenant, station, shift_id, original_paise,
                             corrected_paise, reason, actor, created_at""",
                (tenant, station, shift_id, close_id, original, corrected, reason, actor, key),
            ).fetchone()
            # The correction table references the close by scoped shift; expose
            # the immutable close ID without changing the pinned migration.
            return self._result((row[0], row[1], row[2], row[3], close_id, *row[4:])), True

        return run_command_transaction(self.db, command)

    def get(self, tenant, station, shift_id):
        # End the read transaction before returning the connection to its
        # worker. No caller-supplied tenant or actor is used.
        with self.db.transaction():
            row = self.db.execute(
                """SELECT c.id, c.tenant, c.station, c.shift_id, s.id, c.original_paise,
                          c.corrected_paise, c.reason, c.actor, c.created_at
                     FROM fuelops_shift_cash_correction c
                     JOIN fuelops_shift_close s USING (tenant, station, shift_id)
                    WHERE c.tenant = %s AND c.station = %s AND c.shift_id = %s""",
                (tenant, station, shift_id),
            ).fetchone()
            if row is None:
                raise ApiError(404, "correction_not_found")
            return self._result(row)


def route_request(environ):
    """Classify only the two correction routes before acquiring a connection.

    The returned station is syntactically validated; authorization and any
    shift ID validation remain the caller's responsibility.
    """
    parts = environ.get("PATH_INFO", "").strip("/").split("/")
    if (len(parts) not in (5, 6) or parts[:2] != ["v1", "stations"]
            or parts[3] != "shifts"):
        raise ApiError(404, "not_found")
    station = identifier(parts[2], "station")
    method = environ.get("REQUEST_METHOD", "")
    if len(parts) == 5 and parts[4] == "correct":
        if method != "POST":
            raise ApiError(405, "method_not_allowed")
        return station, "correct", None, "shift:approve"
    if len(parts) == 6 and parts[5] == "correction":
        if method != "GET":
            raise ApiError(405, "method_not_allowed")
        return station, "correction", parts[4], "stock:read"
    raise ApiError(404, "not_found")


def error_response(start_response, exc):
    statuses = {400: "400 Bad Request", 401: "401 Unauthorized",
                403: "403 Forbidden", 404: "404 Not Found",
                405: "405 Method Not Allowed", 409: "409 Conflict",
                415: "415 Unsupported Media Type",
                503: "503 Service Unavailable"}
    return json_response(start_response, statuses[exc.status], {"error": exc.code})


def application(connection):
    """WSGI adapter for only the PostgreSQL correction command/read routes.

    This deliberately does not fall through to the SQLite application. The
    hosting boundary must route these two paths explicitly and inject a
    verified principal. It is not a production database or gateway setup.
    """
    store = PostgresCorrectionStore(connection)

    def app(environ, start_response):
        try:
            station, action, shift_id, permission = route_request(environ)
            principal = environ.get("fuelops.principal")
            authorize(principal, station, permission)
            if action == "correct":
                result, created = store.correct(
                    principal, station, read_payload(environ),
                    environ.get("HTTP_IDEMPOTENCY_KEY"),
                )
                return json_response(
                    start_response, "201 Created" if created else "200 OK", result,
                )
            shift_id = identifier(shift_id, "shift_id")
            return json_response(
                start_response, "200 OK",
                store.get(principal.tenant, station, shift_id),
            )
        except ApiError as exc:
            return error_response(start_response, exc)

    return app
