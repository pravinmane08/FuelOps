"""Synthetic restricted alert-history pagination and gateway contracts."""
from contextlib import contextmanager
from datetime import datetime, timezone
from io import BytesIO
import json
import os
import unittest
import uuid
from unittest.mock import patch

from identity_adapter import TokenVerificationError
from postgres.reconciliation_alert_history import (
    HISTORY_SQL, InvalidAuditCursor, SyntheticReconciliationAlertHistory,
    decode_cursor,
)
from postgres.reconciliation_claim import SyntheticReconciliationAlertClaims
from postgres.reconciliation_retry import SyntheticReconciliationAlertRetryQueue
from postgres.reconciliation_retry_gateway import (
    HISTORY_PATH, REQUEUE_PATH, application,
)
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
DEAD_AT = datetime(2026, 1, 3, tzinfo=timezone.utc)
REQUEUED_AT = datetime(2026, 1, 2, tzinfo=timezone.utc)


def dead_letter_row(event_id=9, occurred_at=DEAD_AT):
    return (
        "dead_letter", event_id, occurred_at, "conflict", 60, START, 2,
        1, 5, "alert_transport_unavailable", None, None, None,
    )


def requeue_row(event_id=4, occurred_at=REQUEUED_AT,
                reviewer_tenant="synthetic-tenant", reviewer_actor="reviewer"):
    return (
        "requeue", event_id, occurred_at, "conflict", 60, START, 2,
        2, None, None, "operator_reviewed", reviewer_tenant, reviewer_actor,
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


def invoke(app, *, method="GET", path=HISTORY_PATH, query="", token="reviewer-token",
           payload=None):
    body = b"" if payload is None else json.dumps(payload).encode("utf-8")
    environ = {
        "REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": query,
        "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(body)),
        "wsgi.input": BytesIO(body),
    }
    if token is not None:
        environ["HTTP_AUTHORIZATION"] = "Bearer " + token
    response = {}

    def start(status, headers):
        response["status"] = int(status.split()[0])
        response["headers"] = dict(headers)

    response["body"] = json.loads(b"".join(app(environ, start)))
    return response


class Cursor:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


class Connection:
    def __init__(self, results):
        self.results = iter(results)
        self.calls = []

    def execute(self, query, params):
        self.calls.append((query, params))
        return Cursor(next(self.results))


class HistoryUnitTests(unittest.TestCase):
    def test_keyset_page_and_cursor_round_trip(self):
        rows = [dead_letter_row(), requeue_row(), dead_letter_row(
            event_id=8, occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )]
        connection = Connection([rows[:3], rows[2:]])
        leases = []

        @contextmanager
        def scope(*, deadline):
            leases.append(deadline)
            yield connection

        history = SyntheticReconciliationAlertHistory(scope)
        with patch(
            "postgres.reconciliation_alert_history.run_read_transaction",
            side_effect=lambda conn, operation, *, deadline: operation(),
        ):
            first = history.page(
                deadline=RequestDeadline(10, clock=lambda: 1), limit=2,
            )
            self.assertEqual([item["type"] for item in first["items"]],
                             ["dead_letter", "requeue"])
            self.assertEqual(first["items"][1]["reviewer"], {
                "tenant": "synthetic-tenant", "actor": "reviewer",
            })
            self.assertIsNotNone(first["next_cursor"])
            decoded = decode_cursor(first["next_cursor"])
            self.assertEqual(decoded, (REQUEUED_AT, "requeue", 4))

            second = history.page(
                deadline=RequestDeadline(10, clock=lambda: 1), limit=2,
                cursor=first["next_cursor"],
            )
        self.assertEqual([item["type"] for item in second["items"]], ["dead_letter"])
        self.assertIsNone(second["next_cursor"])
        self.assertEqual(len(leases), 2)
        self.assertIn("UNION ALL", connection.calls[0][0])
        self.assertIn("ORDER BY occurred_at DESC, event_type ASC, id DESC",
                      connection.calls[0][0])
        self.assertEqual(connection.calls[0][1][-1], 3)
        self.assertEqual(connection.calls[1][1][0], REQUEUED_AT)
        self.assertEqual(connection.calls[1][1][3], "requeue")
        self.assertEqual(connection.calls[1][1][-1], 3)

    def test_legacy_requeue_without_attribution_is_explicitly_unattributed(self):
        connection = Connection([[requeue_row(reviewer_tenant=None, reviewer_actor=None)]])
        @contextmanager
        def scope(*, deadline):
            yield connection
        history = SyntheticReconciliationAlertHistory(scope)
        with patch(
            "postgres.reconciliation_alert_history.run_read_transaction",
            side_effect=lambda conn, operation, *, deadline: operation(),
        ):
            page = history.page(
                deadline=RequestDeadline(10, clock=lambda: 1), limit=10,
            )
        self.assertIsNone(page["items"][0]["reviewer"])

    def test_invalid_cursor_and_bad_rows_fail_closed(self):
        leases = []
        @contextmanager
        def scope(*, deadline):
            leases.append(deadline)
            yield Connection([[dead_letter_row()]])
        history = SyntheticReconciliationAlertHistory(scope)
        with self.assertRaises(InvalidAuditCursor):
            history.page(
                deadline=RequestDeadline(10, clock=lambda: 1), cursor="not!base64",
            )
        self.assertEqual(leases, [])

        bad = requeue_row(reviewer_actor=None)
        connection = Connection([[bad]])
        @contextmanager
        def bad_scope(*, deadline):
            yield connection
        with patch(
            "postgres.reconciliation_alert_history.run_read_transaction",
            side_effect=lambda conn, operation, *, deadline: operation(),
        ):
            with self.assertRaisesRegex(ValueError, "reviewer"):
                SyntheticReconciliationAlertHistory(bad_scope).page(
                    deadline=RequestDeadline(10, clock=lambda: 1),
                )

    def test_cursor_rejects_noncanonical_values(self):
        for value in ("", "=", "e30", "A" * 513, "not-base64!"):
            with self.subTest(value=value), self.assertRaises(InvalidAuditCursor):
                decode_cursor(value)


class HistoryGatewayTests(unittest.TestCase):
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

    def test_verified_global_reviewer_and_bounded_history_route(self):
        app = self.make_app([[dead_letter_row()]])
        for token, status in (
            (None, 401), ("ordinary-token", 403),
            ("viewer-token", 403), ("other-token", 403),
        ):
            result = invoke(app, token=token)
            self.assertEqual(result["status"], status)
        self.assertEqual(self.leases, [])

        with patch(
            "postgres.reconciliation_alert_history.run_read_transaction",
            side_effect=lambda connection, operation, *, deadline: operation(),
        ):
            page = invoke(app, query="limit=1")
        self.assertEqual(page["status"], 200)
        self.assertEqual(page["body"]["event"],
                         "correction_reconciliation_alert_history")
        self.assertEqual(page["body"]["items"][0]["type"], "dead_letter")
        self.assertIsNone(page["body"]["next_cursor"])
        self.assertEqual(len(self.leases), 1)
        self.assertEqual(
            [event["route"] for event in self.events],
            ["reconciliation.alert_dead_letter"] * 5,
        )
        encoded = json.dumps(page["body"])
        self.assertNotIn("reviewer-token", encoded)
        self.assertNotIn("provider response", encoded)

    def test_history_query_and_method_validation_happen_before_lease(self):
        app = self.make_app()
        for query in (
            "limit=0", "limit=101", "limit=01", "limit=1&limit=2",
            "actor=reviewer", "cursor=", "limit=1&unknown=x",
        ):
            result = invoke(app, query=query)
            self.assertEqual(result["status"], 400)
        self.assertEqual(invoke(app, method="POST")["status"], 405)
        self.assertEqual(self.leases, [])


@unittest.skipUnless(
    ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database",
)
class PostgresHistoryGatewayTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_alert_history_" + uuid.uuid4().hex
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

    def test_history_contains_dead_letter_and_verified_requeue_across_pages(self):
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
        queue = SyntheticReconciliationAlertRetryQueue(
            self.scope, max_attempts=1,
        )
        claimed = queue.claim_due(deadline=deadline, limit=1)
        self.assertEqual(len(claimed), 1)
        failed = queue.record_failure(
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
        queued = invoke(
            app, method="POST", path=REQUEUE_PATH,
            payload={
                "entry": claimed[0]["entry"], "generation": 1,
                "reason_code": "operator_reviewed",
            },
        )
        self.assertEqual(queued["status"], 202)

        first = invoke(app, query="limit=1")
        self.assertEqual(first["status"], 200)
        self.assertEqual(first["body"]["items"][0]["type"], "requeue")
        self.assertEqual(first["body"]["items"][0]["reviewer"], {
            "tenant": "synthetic-tenant", "actor": "reviewer",
        })
        cursor = first["body"]["next_cursor"]
        self.assertIsInstance(cursor, str)

        second = invoke(app, query="limit=1&cursor=" + cursor)
        self.assertEqual(second["status"], 200)
        self.assertEqual(second["body"]["items"][0]["type"], "dead_letter")
        self.assertIsNone(second["body"]["next_cursor"])
        self.assertNotIn("reviewer-token", json.dumps(events))


if __name__ == "__main__":
    unittest.main()
