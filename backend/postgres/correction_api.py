"""Synthetic PostgreSQL correction command adapter.

Compose inside verified identity and outside request telemetry. The caller owns
one psycopg connection per worker, with an isolated, trusted search_path and
READ COMMITTED isolation. This module never opens a connection or selects a
production database. Apply migrations before constructing the adapter.
"""
from shift_api import MONEY, nonnegative_scaled, rupees
from shift_correction_api import REASONS
from lifecycle_api import _key
from postgres.transaction_retry import run_command_transaction, run_read_transaction
from stock_api import (
    ApiError, authorize, identifier, json_response, read_payload,
)


class CommitOutcomeUnknown(Exception):
    """Validated command fingerprint for an ambiguous commit, never a response.

    The gateway may use this only after the command lease has exited. Keep the
    key out of the exception message and never log or serialize this object.
    """

    def __init__(self, shift_id, corrected, reason, key):
        super().__init__("commit_outcome_unknown")
        self.shift_id = shift_id
        self.corrected = corrected
        self.reason = reason
        self.key = key


class PostgresCorrectionStore:
    """One append-only correction per close, serialized by the station lock."""

    def __init__(self, connection, *, deadline=None):
        self.db = connection
        self.deadline = deadline

    @staticmethod
    def _result(row):
        (fact_id, tenant, station, shift_id, original, corrected,
         reason, actor, created_at) = row
        return {
            "id": fact_id, "tenant": tenant, "station": station,
            "shift_id": shift_id,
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
                """SELECT id, tenant, station, shift_id, original_paise,
                          corrected_paise, reason, actor, created_at
                     FROM fuelops_shift_cash_correction
                    WHERE tenant = %s AND station = %s AND idempotency_key = %s""",
                (tenant, station, key),
            ).fetchone()
            if prior:
                if (prior[3], prior[5], prior[6], prior[7]) != (
                        shift_id, corrected, reason, actor):
                    raise ApiError(409, "idempotency_conflict")
                return self._result(prior), False
            close = self.db.execute(
                """SELECT collected_paise FROM fuelops_shift_close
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
            original = close[0]
            if corrected == original:
                raise ApiError(400, "unchanged_cash")
            row = self.db.execute(
                """INSERT INTO fuelops_shift_cash_correction
                   (tenant, station, shift_id, original_paise, corrected_paise,
                    reason, actor, idempotency_key)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   RETURNING id, tenant, station, shift_id, original_paise,
                             corrected_paise, reason, actor, created_at""",
                (tenant, station, shift_id, original, corrected, reason, actor, key),
            ).fetchone()
            return self._result(row), True

        return run_command_transaction(self.db, command, deadline=self.deadline)

    def outcome(self, principal, station, shift_id, key):
        """Observe a committed key without issuing or replaying a command.

        Absence is not proof of rollback: an in-flight or unavailable commit
        may still be unresolved. A key belonging to another shift/actor is a
        conflict, not evidence for this caller.
        """
        key = _key(key)

        def read():
            row = self.db.execute(
                """SELECT id, tenant, station, shift_id, original_paise,
                          corrected_paise, reason, actor, created_at
                     FROM fuelops_shift_cash_correction
                    WHERE tenant = %s AND station = %s AND idempotency_key = %s""",
                (principal.tenant, station, key),
            ).fetchone()
            if row is None:
                raise ApiError(404, "correction_outcome_not_found")
            if (row[3], row[7]) != (shift_id, principal.actor):
                raise ApiError(409, "idempotency_conflict")
            return self._result(row)

        return run_read_transaction(self.db, read, deadline=self.deadline)

    def get(self, tenant, station, shift_id):
        # End the bounded read transaction before returning the connection to
        # its worker. No caller-supplied tenant or actor is used.
        def read():
            row = self.db.execute(
                """SELECT id, tenant, station, shift_id, original_paise,
                          corrected_paise, reason, actor, created_at
                     FROM fuelops_shift_cash_correction
                    WHERE tenant = %s AND station = %s AND shift_id = %s""",
                (tenant, station, shift_id),
            ).fetchone()
            if row is None:
                raise ApiError(404, "correction_not_found")
            return self._result(row)

        return run_read_transaction(self.db, read, deadline=self.deadline)


def route_request(environ):
    """Classify only correction routes before acquiring a connection.

    The returned station is syntactically validated; authorization and any
    shift ID validation remain the caller's responsibility.
    """
    parts = environ.get("PATH_INFO", "").strip("/").split("/")
    if (len(parts) not in (5, 6, 7) or parts[:2] != ["v1", "stations"]
            or parts[3] != "shifts"):
        raise ApiError(404, "not_found")
    station = identifier(parts[2], "station")
    method = environ.get("REQUEST_METHOD", "")
    if len(parts) == 5 and parts[4] == "correct":
        if method != "POST":
            raise ApiError(405, "method_not_allowed")
        return station, "correct", None, "shift:approve"
    if len(parts) == 7 and parts[5:] == ["correction", "outcome"]:
        if method != "GET":
            raise ApiError(405, "method_not_allowed")
        return station, "correction_outcome", parts[4], "shift:approve"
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


def application(connection, *, deadline=None, defer_commit_unknown=False):
    """WSGI adapter for only the PostgreSQL correction command/read/outcome routes.

    This deliberately does not fall through to the SQLite application. The
    hosting boundary must route these two paths explicitly and inject a
    verified principal. It is not a production database or gateway setup.
    """
    store = PostgresCorrectionStore(connection, deadline=deadline)

    def app(environ, start_response):
        try:
            station, action, shift_id, permission = route_request(environ)
            principal = environ.get("fuelops.principal")
            authorize(principal, station, permission)
            if action == "correct":
                payload = read_payload(environ)
                key = environ.get("HTTP_IDEMPOTENCY_KEY")
                try:
                    result, created = store.correct(principal, station, payload, key)
                except ApiError as exc:
                    if defer_commit_unknown and exc.code == "commit_outcome_unknown":
                        # The command already passed this validation before
                        # entering its transaction. Preserve only the validated
                        # fingerprint for a fresh-lease, read-only observation.
                        shift, corrected, reason, key = store._validate(payload, key)
                        raise CommitOutcomeUnknown(shift, corrected, reason, key) from None
                    raise
                return json_response(
                    start_response, "201 Created" if created else "200 OK", result,
                )
            shift_id = identifier(shift_id, "shift_id")
            if action == "correction_outcome":
                result = store.outcome(
                    principal, station, shift_id,
                    environ.get("HTTP_IDEMPOTENCY_KEY"),
                )
            else:
                result = store.get(principal.tenant, station, shift_id)
            return json_response(start_response, "200 OK", result)
        except ApiError as exc:
            return error_response(start_response, exc)

    return app
