"""Synthetic verified global alert-review gateway contracts."""
from contextlib import contextmanager
from datetime import datetime, timezone
from io import BytesIO
import json
import os
import unittest
import uuid
from unittest.mock import patch

from identity_adapter import TokenVerificationError
from postgres.reconciliation_claim import SyntheticReconciliationAlertClaims
from postgres.reconciliation_delivery import (
    SyntheticReconciliationAlertConsumer, SyntheticReconciliationAlertSink,
)
from postgres.reconciliation_outbox import SyntheticReconciliationAlertOutbox
from postgres.reconciliation_review_gateway import PATH, application
from postgres.reconciliation_route import SyntheticReconciliationAlertRouteSink
from postgres.request_deadline import RequestDeadline

try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None

from postgres.migrate import apply_migrations

DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)
ISSUER = "https://issuer.synthetic.invalid"
AUDIENCE = "fuelops-synthetic"
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
ENTRY = {
    "event": "correction_reconciliation_alert_outbox",
    "outcome": "conflict", "count": 2, "window_seconds": 60,
    "window_start": "2026-01-01T00:00:00Z", "route": "security_review",
}


def verifier(token):
    identities = {
        "reviewer-token": ("synthetic-tenant", "reviewer", "supervisor"),
        "ordinary-token": ("synthetic-tenant", "ordinary", "supervisor"),
        "viewer-token": ("synthetic-tenant", "reviewer", "viewer"),
        "other-token": ("other-tenant", "reviewer", "supervisor"),
    }
    if token not in identities:
        raise TokenVerificationError()
    tenant, actor, role = identities[token]
    return {"iss": ISSUER, "aud": AUDIENCE, "exp": 200,
            "sub": actor, "tenant": tenant, "role": role,
            "stations": ["station-1"]}


def invoke(app, *, method="GET", path=PATH, query="", token="reviewer-token",
           payload=None, content_type="application/json", extra=None):
    body = b"" if payload is None else json.dumps(payload).encode("utf-8")
    environ = {
        "REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": query,
        "CONTENT_TYPE": content_type, "CONTENT_LENGTH": str(len(body)),
        "wsgi.input": BytesIO(body),
    }
    if token is not None:
        environ["HTTP_AUTHORIZATION"] = "Bearer " + token
    environ.update(extra or {})
    response = {}

    def start(status, headers):
        response["status"] = int(status.split()[0])
        response["headers"] = dict(headers)

    response["body"] = json.loads(b"".join(app(environ, start)))
    return response


class Cursor:
    def __init__(self, result):
        self.result = result

    def fetchall(self):
        return self.result

    def fetchone(self):
        return self.result


class Connection:
    def __init__(self, results):
        self.results = iter(results)

    def execute(self, _query, _params):
        return Cursor(next(self.results))


class GatewayTests(unittest.TestCase):
    def make_app(self, results=()):
        self.leases, self.events = [], []
        conn = Connection(results)

        @contextmanager
        def scope(*, deadline):
            self.leases.append(deadline)
            yield conn

        return application(
            scope, verifier, ISSUER, AUDIENCE, self.events.append,
            reviewer_tenant="synthetic-tenant", reviewer_actor="reviewer",
            identity_clock=lambda: 100,
        )

    def test_verified_global_reviewer_before_validation_or_lease(self):
        app = self.make_app()
        for token, status in ((None, 401), ("invalid-token", 401),
                              ("ordinary-token", 403), ("viewer-token", 403),
                              ("other-token", 403)):
            result = invoke(app, method="POST", token=token, payload={"secret": "not-read"},
                            extra={"fuelops.principal": object(),
                                   "HTTP_X_ACTOR": "reviewer"})
            self.assertEqual(result["status"], status)
            self.assertNotIn("secret", json.dumps(result))
        self.assertEqual(self.leases, [])
        self.assertEqual([event["route"] for event in self.events],
                         ["reconciliation.alert_review"] * 5)
        self.assertNotIn("reviewer-token", json.dumps(self.events))

    def test_bounded_queue_and_idempotent_marker(self):
        app = self.make_app([
            [("conflict", 60, START, 2, "security_review")],
            ("conflict",), None,
            ("security_review", "synthetic-tenant", "reviewer"),
        ])
        with patch("postgres.reconciliation_review.run_read_transaction",
                   side_effect=lambda connection, op, *, deadline: op()), \
             patch("postgres.reconciliation_review.run_command_transaction",
                   side_effect=lambda connection, op, *, deadline: op()):
            page = invoke(app, query="limit=1")
            self.assertEqual(page["status"], 200)
            self.assertEqual(page["body"], {
                "event": "correction_reconciliation_alert_review_queue",
                "items": [ENTRY],
            })
            created = invoke(app, method="POST", payload=ENTRY)
            replay = invoke(app, method="POST", payload=ENTRY)
        self.assertEqual((created["status"], replay["status"]), (201, 200))
        self.assertEqual(created["body"], {
            "event": "correction_reconciliation_alert_review", "recorded": True,
        })
        self.assertFalse(replay["body"]["recorded"])
        self.assertEqual(len(self.leases), 3)
        self.assertTrue(all(isinstance(deadline, RequestDeadline) for deadline in self.leases))
        self.assertEqual([event["status"] for event in self.events], [200, 201, 200])
        self.assertNotIn("reviewer", json.dumps(self.events))

    def test_invalid_routes_queries_and_entries_fail_before_lease(self):
        app = self.make_app()
        for query in ("limit=0", "limit=101", "limit=01", "limit=1&limit=2",
                      "tenant=synthetic-tenant", "limit=1&actor=reviewer", "x"):
            self.assertEqual(invoke(app, query=query)["status"], 400)
        self.assertEqual(invoke(app, path=PATH + "/extra")["status"], 404)
        self.assertEqual(invoke(app, method="DELETE")["status"], 405)
        self.assertEqual(invoke(app, method="POST", query="limit=1", payload=ENTRY)["status"], 400)
        self.assertEqual(invoke(app, method="POST", payload=ENTRY,
                                content_type="text/plain")["status"], 415)
        for entry in ({**ENTRY, "route": "operations_review"},
                      {**ENTRY, "actor": "reviewer"},
                      {**ENTRY, "count": True}, None):
            self.assertEqual(invoke(app, method="POST", payload=entry)["status"], 400)
        self.assertEqual(self.leases, [])

    def test_unknown_entry_and_ambiguous_commit_fail_closed(self):
        app = self.make_app([None, None])
        with patch("postgres.reconciliation_review.run_command_transaction",
                   side_effect=lambda connection, op, *, deadline: op()):
            result = invoke(app, method="POST", payload=ENTRY)
        self.assertEqual((result["status"], result["body"]),
                         (409, {"error": "review_entry_conflict"}))
        app = self.make_app()
        with patch("postgres.reconciliation_review.run_command_transaction",
                   side_effect=__import__("stock_api").ApiError(503, "commit_outcome_unknown")):
            result = invoke(app, method="POST", payload=ENTRY)
        self.assertEqual((result["status"], result["body"]),
                         (503, {"error": "commit_outcome_unknown"}))
        self.assertEqual(len(self.leases), 1)

    def test_configuration_is_explicit(self):
        @contextmanager
        def scope(*, deadline):
            yield None

        for tenant, actor in (("", "reviewer"), ("synthetic-tenant", "bad actor")):
            with self.assertRaises(ValueError):
                application(scope, verifier, ISSUER, AUDIENCE, lambda event: None,
                            reviewer_tenant=tenant, reviewer_actor=actor)


@unittest.skipUnless(ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database")
class PostgresGatewayTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_review_gateway_" + uuid.uuid4().hex
        self.admin = psycopg.connect(DSN, autocommit=True)
        self.admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.db = self.connect()
        apply_migrations(self.db, expected_schema=self.schema)
        self.leases = []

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

    def test_verified_queue_and_marker_against_disposable_schema(self):
        @contextmanager
        def scope(*, deadline):
            conn = self.connect()
            self.leases.append(conn)
            try:
                yield conn
            finally:
                conn.close()

        deadline = RequestDeadline(20)
        for _ in range(2):
            self.db.execute(
                """INSERT INTO fuelops_correction_reconciliation_audit
                   (request_id, outcome) VALUES (%s, 'conflict')""",
                (uuid.uuid4().hex,),
            )
        self.db.commit()
        claims = SyntheticReconciliationAlertClaims(scope, threshold=2, window_seconds=3600)
        outbox = SyntheticReconciliationAlertOutbox(scope)
        delivery = SyntheticReconciliationAlertSink(scope)
        route = SyntheticReconciliationAlertRouteSink(scope, delivery)
        self.assertEqual(len(claims.claim(deadline=deadline)), 1)
        SyntheticReconciliationAlertConsumer(outbox, route).run_once(deadline=deadline)
        self.leases.clear()
        app = application(
            scope, verifier, ISSUER, AUDIENCE, lambda event: None,
            reviewer_tenant="synthetic-tenant", reviewer_actor="reviewer",
            identity_clock=lambda: 100,
        )
        self.assertEqual(invoke(app, token="ordinary-token")["status"], 403)
        self.assertEqual(self.leases, [])
        page = invoke(app, query="limit=1")
        self.assertEqual(page["status"], 200)
        entry = page["body"]["items"][0]
        self.assertEqual(entry["route"], "security_review")
        self.assertEqual(invoke(
            app, method="POST", payload=entry,
            extra={"HTTP_X_ACTOR": "spoofed-actor"},
        )["status"], 201)
        self.assertEqual(invoke(app, method="POST", payload=entry)["status"], 200)
        self.assertEqual(invoke(app)["body"]["items"], [])
        self.assertTrue(all(conn.closed for conn in self.leases))
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_correction_alert_review").fetchone()[0], 1)
        self.assertEqual(self.db.execute(
            """SELECT reviewer_tenant, reviewer_actor
                 FROM fuelops_correction_alert_review"""
        ).fetchone(), ("synthetic-tenant", "reviewer"))
        self.db.commit()


if __name__ == "__main__":
    unittest.main()
