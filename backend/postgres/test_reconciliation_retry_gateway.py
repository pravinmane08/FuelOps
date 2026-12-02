"""Synthetic verified dead-letter inspection and requeue gateway contracts."""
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
from postgres.reconciliation_retry import SyntheticReconciliationAlertRetryQueue
from postgres.reconciliation_retry_gateway import PATH, REQUEUE_PATH, application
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
    "window_start": "2026-01-01T00:00:00Z",
}
DEAD_AT = datetime(2026, 1, 1, 0, 1, tzinfo=timezone.utc)
DEAD_ROW = (
    "conflict", 60, START, 2, 1, 5,
    "alert_transport_unavailable", DEAD_AT,
)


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
    return {
        "iss": ISSUER, "aud": AUDIENCE, "exp": 200,
        "sub": actor, "tenant": tenant, "role": role,
        "stations": ["station-1"],
    }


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
        self.calls = []

    def execute(self, query, params):
        self.calls.append((query, params))
        return Cursor(next(self.results))


class GatewayTests(unittest.TestCase):
    def make_app(self, results=()):
        self.leases, self.events = [], []
        self.connection = Connection(results)

        @contextmanager
        def scope(*, deadline):
            self.leases.append(deadline)
            yield self.connection

        return application(
            scope, verifier, ISSUER, AUDIENCE, self.events.append,
            reviewer_tenant="synthetic-tenant", reviewer_actor="reviewer",
            identity_clock=lambda: 100,
        )

    def test_verified_global_reviewer_before_lease_or_body_read(self):
        app = self.make_app()
        for token, status in (
            (None, 401), ("invalid-token", 401), ("ordinary-token", 403),
            ("viewer-token", 403), ("other-token", 403),
        ):
            result = invoke(
                app, method="POST", path=REQUEUE_PATH, token=token,
                payload={"secret": "must-not-be-read"},
                extra={"fuelops.principal": object(), "HTTP_X_ACTOR": "reviewer"},
            )
            self.assertEqual(result["status"], status)
            self.assertNotIn("secret", json.dumps(result))
        self.assertEqual(self.leases, [])
        self.assertEqual(
            [event["route"] for event in self.events],
            ["reconciliation.alert_dead_letter"] * 5,
        )
        self.assertNotIn("reviewer-token", json.dumps(self.events))

    def test_bounded_dead_letter_page_and_verified_requeue(self):
        app = self.make_app([[DEAD_ROW], (2,), []])
        with patch(
            "postgres.reconciliation_retry.run_read_transaction",
            side_effect=lambda connection, op, *, deadline: op(),
        ), patch(
            "postgres.reconciliation_retry.run_command_transaction",
            side_effect=lambda connection, op, *, deadline: op(),
        ):
            page = invoke(app, query="limit=1")
            self.assertEqual(page["status"], 200)
            self.assertEqual(page["body"]["event"],
                             "correction_reconciliation_alert_dead_letters")
            self.assertEqual(page["body"]["items"][0], {
                "entry": ENTRY,
                "generation": 1,
                "attempt_count": 5,
                "failure_code": "alert_transport_unavailable",
                "dead_lettered_at": "2026-01-01T00:01:00.000000Z",
            })
            self.assertNotIn("reviewer", json.dumps(page["body"]))

            queued = invoke(app, method="POST", path=REQUEUE_PATH, payload={
                "entry": ENTRY, "generation": 1,
                "reason_code": "operator_reviewed",
            })
            self.assertEqual(queued["status"], 202)
            self.assertEqual(queued["body"], {
                "event": "correction_reconciliation_alert_requeue",
                "queued": True, "generation": 2,
            })
            self.assertNotIn("reviewer", json.dumps(queued["body"]))

            empty = invoke(app, query="limit=1")
            self.assertEqual(empty["status"], 200)
            self.assertEqual(empty["body"]["items"], [])

        self.assertEqual(len(self.leases), 3)
        self.assertTrue(all(isinstance(item, RequestDeadline) for item in self.leases))
        params = self.connection.calls[1][1]
        self.assertEqual(params[-3:], (
            "operator_reviewed", "synthetic-tenant", "reviewer",
        ))
        self.assertEqual([event["status"] for event in self.events], [200, 202, 200])
        self.assertNotIn("reviewer-token", json.dumps(self.events))

    def test_invalid_routes_queries_and_payloads_fail_before_lease(self):
        app = self.make_app()
        for query in ("limit=0", "limit=101", "limit=01", "limit=1&limit=2",
                      "tenant=synthetic-tenant", "limit=1&actor=reviewer", "x"):
            self.assertEqual(invoke(app, query=query)["status"], 400)
        self.assertEqual(invoke(app, path=PATH + "/extra")["status"], 404)
        self.assertEqual(invoke(app, method="DELETE")["status"], 405)
        self.assertEqual(invoke(app, method="POST", payload={
            "entry": ENTRY, "generation": 1, "reason_code": "operator_reviewed",
        })["status"], 405)
        for payload in (
            {"entry": ENTRY, "generation": 1, "reason_code": "operator_reviewed",
             "reviewer": {"tenant": "spoofed", "actor": "spoofed"}},
            {"entry": {**ENTRY, "tenant": "spoofed"}, "generation": 1,
             "reason_code": "operator_reviewed"},
            {"entry": ENTRY, "generation": True, "reason_code": "operator_reviewed"},
            {"entry": ENTRY, "generation": 0, "reason_code": "operator_reviewed"},
            {"entry": ENTRY, "generation": 1, "reason_code": "free text"},
            None,
        ):
            self.assertEqual(invoke(
                app, method="POST", path=REQUEUE_PATH, payload=payload,
            )["status"], 400)
        self.assertEqual(invoke(
            app, method="POST", path=REQUEUE_PATH, query="limit=1",
            payload={"entry": ENTRY, "generation": 1,
                     "reason_code": "operator_reviewed"},
        )["status"], 400)
        self.assertEqual(invoke(
            app, method="POST", path=REQUEUE_PATH,
            payload={"entry": ENTRY, "generation": 1,
                     "reason_code": "operator_reviewed"},
            content_type="text/plain",
        )["status"], 415)
        self.assertEqual(self.leases, [])

    def test_stale_requeue_and_ambiguous_commit_fail_closed(self):
        app = self.make_app([None])
        with patch(
            "postgres.reconciliation_retry.run_command_transaction",
            side_effect=lambda connection, op, *, deadline: op(),
        ):
            stale = invoke(app, method="POST", path=REQUEUE_PATH, payload={
                "entry": ENTRY, "generation": 1,
                "reason_code": "operator_reviewed",
            })
        self.assertEqual((stale["status"], stale["body"]), (
            409, {"error": "dead_letter_requeue_conflict"},
        ))

        app = self.make_app([])
        with patch(
            "postgres.reconciliation_retry.run_command_transaction",
            side_effect=__import__("stock_api").ApiError(
                503, "commit_outcome_unknown",
            ),
        ):
            unknown = invoke(app, method="POST", path=REQUEUE_PATH, payload={
                "entry": ENTRY, "generation": 1,
                "reason_code": "operator_reviewed",
            })
        self.assertEqual((unknown["status"], unknown["body"]), (
            503, {"error": "commit_outcome_unknown"},
        ))
        # make_app resets the tracked leases for the second request.
        self.assertEqual(len(self.leases), 1)

    def test_configuration_requires_exact_identifiers(self):
        @contextmanager
        def scope(*, deadline):
            yield None

        for tenant, actor in (("", "reviewer"), ("synthetic-tenant", "bad actor")):
            with self.assertRaises(ValueError):
                application(
                    scope, verifier, ISSUER, AUDIENCE, lambda event: None,
                    reviewer_tenant=tenant, reviewer_actor=actor,
                )


@unittest.skipUnless(
    ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database",
)
class PostgresGatewayTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_retry_gateway_" + uuid.uuid4().hex
        self.admin = psycopg.connect(DSN, autocommit=True)
        self.admin.execute(
            sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)),
        )
        self.db = self.connect()
        apply_migrations(self.db, expected_schema=self.schema)

        @contextmanager
        def scope(*, deadline):
            connection = self.connect()
            try:
                yield connection
            finally:
                connection.close()

        self.scope = scope

    def connect(self):
        connection = psycopg.connect(DSN)
        try:
            connection.execute(
                sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema)),
            )
            connection.commit()
            return connection
        except BaseException:
            connection.close()
            raise

    def tearDown(self):
        self.db.close()
        self.admin.execute(
            sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)),
        )
        self.admin.close()

    def test_verified_requeue_persists_only_verified_reviewer(self):
        self.db.execute(
            """INSERT INTO fuelops_correction_reconciliation_audit
               (request_id, outcome) VALUES (%s, 'conflict')""",
            (uuid.uuid4().hex,),
        )
        self.db.commit()
        deadline = RequestDeadline(20)
        claims = SyntheticReconciliationAlertClaims(
            self.scope, threshold=1, window_seconds=60,
        )
        self.assertEqual(len(claims.claim(deadline=deadline)), 1)

        seed_queue = SyntheticReconciliationAlertRetryQueue(
            self.scope, max_attempts=1,
        )
        claimed = seed_queue.claim_due(deadline=deadline, limit=1)
        self.assertEqual(len(claimed), 1)
        failed = seed_queue.record_failure(
            claimed[0]["entry"], lease_token=claimed[0]["lease_token"],
            generation=claimed[0]["generation"], attempt=claimed[0]["attempt"],
            failure_code="alert_transport_unavailable", deadline=deadline,
        )
        self.assertEqual(failed["status"], "dead_lettered")

        events = []
        app = application(
            self.scope, verifier, ISSUER, AUDIENCE, events.append,
            reviewer_tenant="synthetic-tenant", reviewer_actor="reviewer",
            identity_clock=lambda: 100,
        )
        page = invoke(app, query="limit=5")
        self.assertEqual(page["status"], 200)
        self.assertEqual(len(page["body"]["items"]), 1)
        entry = page["body"]["items"][0]["entry"]
        queued = invoke(app, method="POST", path=REQUEUE_PATH, payload={
            "entry": entry, "generation": 1,
            "reason_code": "provider_configuration_fixed",
        })
        self.assertEqual(queued["status"], 202)
        self.assertEqual(invoke(app)["body"]["items"], [])

        attribution = self.db.execute(
            """SELECT reason_code, reviewer_tenant, reviewer_actor
                 FROM fuelops_correction_reconciliation_alert_requeue""",
        ).fetchone()
        self.assertEqual(attribution, (
            "provider_configuration_fixed", "synthetic-tenant", "reviewer",
        ))
        replay = SyntheticReconciliationAlertRetryQueue(
            self.scope,
        ).claim_due(deadline=RequestDeadline(10), limit=1)
        self.assertEqual(len(replay), 1)
        self.assertEqual((replay[0]["generation"], replay[0]["attempt"]), (2, 1))
        self.assertNotIn("reviewer", json.dumps(events))
        self.assertNotIn("reviewer-token", json.dumps(events))


if __name__ == "__main__":
    unittest.main()
