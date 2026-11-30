"""Synthetic correction gateway composition and connection-lease contracts."""
from contextlib import contextmanager
from io import BytesIO
import json
import os
import unittest
import uuid
from unittest.mock import patch

try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None

from identity_adapter import TokenVerificationError
from postgres.correction_api import PostgresCorrectionStore
from postgres.correction_gateway import application
from stock_api import ApiError
from postgres.migrate import apply_migrations
from postgres.test_postgres_correction import OPEN, CLOSE

DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)
ISSUER = "https://issuer.synthetic.invalid"
AUDIENCE = "fuelops-synthetic"
TOKEN = "synthetic-token-secret"
COMMAND = "/v1/stations/station-1/shifts/correct"
READ = "/v1/stations/station-1/shifts/shift-1/correction"
OUTCOME = READ + "/outcome"


def claims(role="supervisor", tenant="tenant-a", actor="supervisor-a"):
    return {
        "iss": ISSUER, "aud": AUDIENCE, "exp": 2000,
        "sub": actor, "tenant": tenant, "role": role,
        "stations": ["station-1"],
    }


def verify(token):
    if token == TOKEN:
        return claims()
    if token == "viewer-token":
        return claims("viewer", actor="viewer-a")
    raise TokenVerificationError()


class GatewayRequests:
    def request(self, app, method, path, *, token=TOKEN, payload=None,
                key=None, spoof=False):
        raw = json.dumps(payload).encode() if payload is not None else b""
        env = {
            "REQUEST_METHOD": method, "PATH_INFO": path,
            "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(raw)),
            "wsgi.input": BytesIO(raw),
            "HTTP_AUTHORIZATION": "Bearer " + token,
            "HTTP_X_FUELOPS_REQUEST_ID": "client-secret-request-id",
        }
        if key is not None:
            env["HTTP_IDEMPOTENCY_KEY"] = key
        if spoof:
            from stock_api import Principal
            env["fuelops.principal"] = Principal(
                "spoof-tenant", "spoof-actor", "supervisor", frozenset(("station-1",)),
            )
            env["HTTP_X_TENANT"] = "spoof-tenant"
        response = []
        body = b"".join(app(env, lambda status, headers: response.append((status, headers))))
        return response[0], json.loads(body)

    @staticmethod
    def payload():
        return {"shift_id": "shift-1", "corrected_collected_rupees": "600.00",
                "reason": "cash_count_error"}


class CorrectionGatewayTests(GatewayRequests, unittest.TestCase):
    def setUp(self):
        self.events = []
        self.leases = []
        self.active = False

        @contextmanager
        def scope(*, deadline=None):
            self.assertFalse(self.active)
            self.active = True
            connection = object()
            self.leases.append(("open", connection))
            try:
                yield connection
            finally:
                self.leases.append(("close", connection))
                self.active = False

        self.scope = scope
        self.app = application(
            scope, verify, ISSUER, AUDIENCE, self.events.append,
            identity_clock=lambda: 1000, telemetry_clock=lambda: 10,
        )

    def test_rejects_before_acquisition_and_ignores_spoofed_principal(self):
        cases = [
            ("POST", COMMAND, "invalid-secret-token", True, "401 Unauthorized"),
            ("POST", COMMAND, "viewer-token", False, "403 Forbidden"),
            ("POST", "/v1/stations/other/shifts/correct", TOKEN, False, "403 Forbidden"),
            ("GET", COMMAND, TOKEN, False, "405 Method Not Allowed"),
            ("GET", "/v1/stations/station-1/shifts/bad!/correction", TOKEN, False,
             "400 Bad Request"),
            ("GET", "/v1/stations/station-1/shifts/bad!/correction/outcome", TOKEN, False,
             "400 Bad Request"),
            ("GET", OUTCOME, "viewer-token", False, "403 Forbidden"),
            ("POST", OUTCOME, TOKEN, False, "405 Method Not Allowed"),
            ("GET", "/private-secret-path", TOKEN, False, "404 Not Found"),
        ]
        for method, path, token, spoof, expected in cases:
            with self.subTest(expected=expected, path=path):
                response, _ = self.request(
                    self.app, method, path, token=token, spoof=spoof,
                )
                self.assertEqual(response[0], expected)
        self.assertEqual(self.leases, [])
        self.assertEqual([event["status"] for event in self.events],
                         [401, 403, 403, 405, 400, 400, 403, 405, 404])
        self.assertEqual(self.events[0]["route"], "shift.correct")
        self.assertEqual(self.events[1]["route"], "shift.correct")
        self.assertNotIn("secret", json.dumps(self.events))

    def test_consumes_and_closes_response_inside_lease(self):
        def adapter(connection, *, deadline=None):
            self.assertTrue(self.active)
            def app(environ, start_response):
                self.assertEqual(environ["fuelops.principal"].tenant, "tenant-a")
                start_response("201 Created", [("Content-Type", "application/json")])
                def body():
                    self.assertTrue(self.active)
                    yield b'{"ok":true}'
                return body()
            return app

        with patch("postgres.correction_gateway.correction_api.application",
                   side_effect=adapter):
            response, body = self.request(
                self.app, "POST", COMMAND, payload=self.payload(), key="fix-1",
            )
        self.assertEqual((response[0], body), ("201 Created", {"ok": True}))
        self.assertFalse(self.active)
        self.assertEqual([kind for kind, _ in self.leases], ["open", "close"])
        self.assertEqual(self.leases[0][1], self.leases[1][1])
        self.assertEqual((self.events[0]["route"], self.events[0]["outcome"]),
                         ("shift.correct", "ok"))
        self.assertEqual(dict(response[1])["X-FuelOps-Request-ID"],
                         self.events[0]["request_id"])

    def test_adapter_failure_releases_lease_and_telemetry_is_secret_safe(self):
        def adapter(connection, *, deadline=None):
            def app(environ, start_response):
                start_response("200 OK", [])
                def body():
                    self.assertTrue(self.active)
                    raise RuntimeError("driver-secret-detail")
                    yield b"unused"
                return body()
            return app

        with patch("postgres.correction_gateway.correction_api.application",
                   side_effect=adapter):
            with self.assertRaisesRegex(RuntimeError, "driver-secret-detail"):
                self.request(self.app, "GET", READ)
        self.assertFalse(self.active)
        self.assertEqual([kind for kind, _ in self.leases], ["open", "close"])
        self.assertEqual((self.events[0]["status"], self.events[0]["outcome"]),
                         (200, "error"))
        self.assertNotIn("secret", json.dumps(self.events))

    def test_configuration_rejects_missing_scope(self):
        with self.assertRaises(ValueError):
            application(None, verify, ISSUER, AUDIENCE, self.events.append)
        with self.assertRaises(ValueError):
            application(self.scope, verify, ISSUER, AUDIENCE, self.events.append,
                        reconcile_unknown="yes")

    def test_opt_in_reconciles_once_on_fresh_lease_without_replaying(self):
        app = application(
            self.scope, verify, ISSUER, AUDIENCE, self.events.append,
            identity_clock=lambda: 1000, telemetry_clock=lambda: 10,
            reconcile_unknown=True,
        )
        fact = {
            "id": 1, "tenant": "tenant-a", "station": "station-1",
            "shift_id": "shift-1", "original_collected_rupees": "590.00",
            "corrected_collected_rupees": "600.00", "delta_rupees": "10.00",
            "reason": "cash_count_error", "actor": "supervisor-a",
            "created_at": "2026-11-30T10:00:00.000000Z",
        }

        def observe(store, principal, station, shift, key):
            self.assertTrue(self.active)
            self.assertEqual([kind for kind, _ in self.leases],
                             ["open", "close", "open"])
            self.assertIs(store.db, self.leases[-1][1])
            self.assertEqual((principal.tenant, station, shift, key),
                             ("tenant-a", "station-1", "shift-1", "fix-secret"))
            return fact

        with patch.object(PostgresCorrectionStore, "correct",
                          side_effect=ApiError(503, "commit_outcome_unknown")) as command, \
                patch.object(PostgresCorrectionStore, "outcome", autospec=True,
                             side_effect=observe) as outcome:
            response, body = self.request(
                app, "POST", COMMAND, payload=self.payload(), key="fix-secret",
            )
        self.assertEqual((response[0], body), ("200 OK", fact))
        self.assertEqual(command.call_count, 1)
        self.assertEqual(outcome.call_count, 1)
        self.assertEqual([kind for kind, _ in self.leases],
                         ["open", "close", "open", "close"])
        self.assertIsNot(self.leases[0][1], self.leases[2][1])
        self.assertEqual((self.events[-1]["route"], self.events[-1]["outcome"]),
                         ("shift.correct", "ok"))
        self.assertEqual(self.events[-2], {
            "event": "correction_reconciliation",
            "request_id": self.events[-1]["request_id"],
            "outcome": "matched",
        })
        self.assertEqual(dict(response[1])["X-FuelOps-Request-ID"],
                         self.events[-2]["request_id"])
        self.assertNotIn("fix-secret", json.dumps(self.events))

    def test_reconciliation_is_opt_in_and_fails_closed(self):
        # The default preserves the explicit operator recovery contract.
        with patch.object(PostgresCorrectionStore, "correct",
                          side_effect=ApiError(503, "commit_outcome_unknown")), \
                patch.object(PostgresCorrectionStore, "outcome") as outcome:
            response, body = self.request(
                self.app, "POST", COMMAND, payload=self.payload(), key="fix-secret",
            )
        self.assertEqual((response[0], body),
                         ("503 Service Unavailable", {"error": "commit_outcome_unknown"}))
        outcome.assert_not_called()
        self.assertEqual(len(self.leases), 2)
        self.assertEqual([e["event"] for e in self.events], ["http_request"])

        app = application(
            self.scope, verify, ISSUER, AUDIENCE, self.events.append,
            identity_clock=lambda: 1000, reconcile_unknown=True,
        )
        for failure, expected in (
            (ApiError(404, "correction_outcome_not_found"), "commit_outcome_unknown"),
            (ApiError(503, "request_deadline_exceeded"), "commit_outcome_unknown"),
            (RuntimeError("driver-secret-detail"), "commit_outcome_unknown"),
            (ApiError(409, "idempotency_conflict"), "idempotency_conflict"),
        ):
            with self.subTest(expected=expected, failure=type(failure).__name__):
                self.leases.clear()
                with patch.object(PostgresCorrectionStore, "correct",
                                  side_effect=ApiError(503, "commit_outcome_unknown")) as command, \
                        patch.object(PostgresCorrectionStore, "outcome",
                                     side_effect=failure) as outcome:
                    response, body = self.request(
                        app, "POST", COMMAND, payload=self.payload(), key="fix-secret",
                    )
                status = "409 Conflict" if expected == "idempotency_conflict" else "503 Service Unavailable"
                self.assertEqual((response[0], body), (status, {"error": expected}))
                self.assertEqual((command.call_count, outcome.call_count), (1, 1))
                self.assertEqual([kind for kind, _ in self.leases],
                                 ["open", "close", "open", "close"])
                expected_recovery = (
                    "not_observed" if failure.code == "correction_outcome_not_found"
                    else "conflict" if failure.code == "idempotency_conflict"
                    else "unavailable"
                ) if isinstance(failure, ApiError) else "unavailable"
                self.assertEqual(self.events[-2], {
                    "event": "correction_reconciliation",
                    "request_id": self.events[-1]["request_id"],
                    "outcome": expected_recovery,
                })
                self.assertNotIn("secret", json.dumps(self.events))

    def test_reconciliation_rejects_mismatched_fact_and_same_connection(self):
        app = application(
            self.scope, verify, ISSUER, AUDIENCE, self.events.append,
            identity_clock=lambda: 1000, reconcile_unknown=True,
        )
        with patch.object(PostgresCorrectionStore, "correct",
                          side_effect=ApiError(503, "commit_outcome_unknown")), \
                patch.object(PostgresCorrectionStore, "outcome", return_value={
                    "corrected_collected_rupees": "601.00", "reason": "cash_count_error",
                }):
            response, body = self.request(
                app, "POST", COMMAND, payload=self.payload(), key="fix-secret",
            )
        self.assertEqual((response[0], body),
                         ("409 Conflict", {"error": "idempotency_conflict"}))
        self.assertEqual(self.events[-2]["outcome"], "conflict")

        shared = object()
        @contextmanager
        def same_scope(*, deadline=None):
            yield shared
        app = application(
            same_scope, verify, ISSUER, AUDIENCE, self.events.append,
            identity_clock=lambda: 1000, reconcile_unknown=True,
        )
        with patch.object(PostgresCorrectionStore, "correct",
                          side_effect=ApiError(503, "commit_outcome_unknown")), \
                patch.object(PostgresCorrectionStore, "outcome") as outcome:
            response, body = self.request(
                app, "POST", COMMAND, payload=self.payload(), key="fix-secret",
            )
        self.assertEqual((response[0], body),
                         ("503 Service Unavailable", {"error": "commit_outcome_unknown"}))
        outcome.assert_not_called()
        self.assertEqual(self.events[-2]["outcome"], "non_fresh")

    def test_reconciliation_signal_sink_failure_does_not_change_response(self):
        def failing_sink(event):
            raise RuntimeError("synthetic sink secret")

        app = application(
            self.scope, verify, ISSUER, AUDIENCE, failing_sink,
            identity_clock=lambda: 1000, reconcile_unknown=True,
        )
        fact = {
            "corrected_collected_rupees": "600.00",
            "reason": "cash_count_error",
        }
        with patch.object(PostgresCorrectionStore, "correct",
                          side_effect=ApiError(503, "commit_outcome_unknown")), \
                patch.object(PostgresCorrectionStore, "outcome", return_value=fact):
            response, body = self.request(
                app, "POST", COMMAND, payload=self.payload(), key="fix-secret",
            )
        self.assertEqual((response[0], body), ("200 OK", fact))
        self.assertFalse(self.active)


@unittest.skipUnless(ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database")
class PostgresCorrectionGatewayTests(GatewayRequests, unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_gateway_" + uuid.uuid4().hex
        self.admin = psycopg.connect(DSN, autocommit=True)
        self.admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.db = self.connect()
        apply_migrations(self.db, expected_schema=self.schema)
        self.db.execute(OPEN, (
            "tenant-a", "station-1", "shift-1", "diesel", 100000,
            "operator", "open-1",
        ))
        self.db.execute(CLOSE, (
            "tenant-a", "station-1", "shift-1", "diesel", 100000, 110000,
            6000, 59000, "operator", "close-1",
        ))
        self.db.commit()
        self.leases = []
        self.events = []

        @contextmanager
        def scope(*, deadline=None):
            conn = self.connect()
            self.leases.append(("open", conn))
            try:
                yield conn
            finally:
                conn.close()
                self.leases.append(("close", conn))

        self.app = application(
            scope, verify, ISSUER, AUDIENCE, self.events.append,
            identity_clock=lambda: 1000,
        )

    def connect(self):
        conn = psycopg.connect(DSN)
        try:
            conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema)))
            conn.commit()
            return conn
        except BaseException:
            conn.close()
            raise

    def tearDown(self):
        self.db.close()
        self.admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)))
        self.admin.close()

    def test_verified_command_replay_read_and_release(self):
        first, fact = self.request(
            self.app, "POST", COMMAND, payload=self.payload(), key="fix-1",
        )
        replay, same = self.request(
            self.app, "POST", COMMAND, payload=self.payload(), key="fix-1",
        )
        read, stored = self.request(self.app, "GET", READ)
        outcome, observed = self.request(self.app, "GET", OUTCOME, key="fix-1")
        denied, _ = self.request(
            self.app, "POST", COMMAND, token="viewer-token",
            payload=self.payload(), key="fix-2",
        )
        self.assertEqual([first[0], replay[0], read[0], outcome[0], denied[0]],
                         ["201 Created", "200 OK", "200 OK", "200 OK", "403 Forbidden"])
        self.assertEqual(fact, same)
        self.assertEqual(fact, stored)
        self.assertEqual(fact, observed)
        self.assertEqual(fact["delta_rupees"], "10.00")
        self.assertNotIn("idempotency_key", fact)
        self.assertEqual([kind for kind, _ in self.leases],
                         ["open", "close"] * 4)
        self.assertTrue(all(conn.closed for _, conn in self.leases))
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_shift_cash_correction"
        ).fetchone()[0], 1)
        self.assertEqual([event["route"] for event in self.events],
                         ["shift.correct", "shift.correct",
                          "shift.correction", "shift.correction_outcome", "shift.correct"])
        self.assertNotIn("secret", json.dumps(self.events))

    def test_real_lost_acknowledgement_reconciles_on_fresh_connection(self):
        from contextlib import contextmanager

        class LostCommitAcknowledgement:
            def __init__(self, connection):
                self.connection = connection
                self.info = connection.info

            def execute(self, query, params=None):
                return self.connection.execute(query, params)

            def cancel_safe(self, *, timeout):
                return self.connection.cancel_safe(timeout=timeout)

            def close(self):
                self.connection.close()

            @contextmanager
            def transaction(self):
                with self.connection.transaction():
                    yield
                error = RuntimeError("synthetic transport secret")
                error.sqlstate = "08006"
                raise error

        leases = []
        @contextmanager
        def scope(*, deadline=None):
            conn = self.connect()
            # libpq no longer exposes backend_pid after close. Capture the
            # synthetic backend identity while the connection is still open.
            pid = conn.info.backend_pid
            leases.append(("open", pid, conn))
            try:
                yield LostCommitAcknowledgement(conn) if len(leases) == 1 else conn
            finally:
                conn.close()
                leases.append(("close", pid, conn))

        app = application(
            scope, verify, ISSUER, AUDIENCE, self.events.append,
            identity_clock=lambda: 1000, reconcile_unknown=True,
        )
        response, fact = self.request(
            app, "POST", COMMAND, payload=self.payload(), key="fix-1",
        )
        self.assertEqual(response[0], "200 OK")
        self.assertEqual((fact["corrected_collected_rupees"], fact["reason"]),
                         ("600.00", "cash_count_error"))
        self.assertEqual([kind for kind, _, _ in leases],
                         ["open", "close", "open", "close"])
        self.assertNotEqual(leases[0][1], leases[2][1])
        self.assertTrue(all(conn.closed for _, _, conn in leases))
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_shift_cash_correction"
        ).fetchone()[0], 1)
        self.db.commit()
        self.assertEqual((self.events[-1]["route"], self.events[-1]["status"]),
                         ("shift.correct", 200))
        self.assertEqual(self.events[-2], {
            "event": "correction_reconciliation",
            "request_id": self.events[-1]["request_id"],
            "outcome": "matched",
        })
        self.assertNotIn("fix-1", json.dumps(self.events))
        self.assertNotIn("transport secret", json.dumps(self.events))


if __name__ == "__main__":
    unittest.main()
