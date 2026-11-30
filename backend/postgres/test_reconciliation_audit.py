"""Synthetic append-only reconciliation evidence and gateway contracts."""
from contextlib import contextmanager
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

from postgres.correction_api import PostgresCorrectionStore
from postgres.correction_gateway import application
from postgres.migrate import apply_migrations
from postgres.reconciliation_audit import SyntheticReconciliationAudit
from postgres.request_deadline import RequestDeadline
from postgres.test_correction_gateway import (
    AUDIENCE, COMMAND, ISSUER, GatewayRequests, verify,
)
from stock_api import ApiError

DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)
REQUEST_ID = "0123456789abcdef0123456789abcdef"
EVENT = {
    "event": "correction_reconciliation",
    "request_id": REQUEST_ID,
    "outcome": "not_observed",
}


class Cursor:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class FakeConnection:
    def __init__(self, rows):
        self.rows = iter(rows)
        self.calls = []

    def execute(self, query, params):
        self.calls.append((query, params))
        return Cursor(next(self.rows))


@contextmanager
def scope_for(connection):
    yield connection


class ReconciliationAuditTests(GatewayRequests, unittest.TestCase):
    def test_validated_append_replay_and_conflict(self):
        deadline = RequestDeadline(10, clock=lambda: 1)
        for rows, expected in (
            ([(EVENT["outcome"],)], True),
            ([None, ("not_observed",)], False),
            ([None, ("conflict",)], "conflict"),
        ):
            connection = FakeConnection(rows)
            audit = SyntheticReconciliationAudit(
                lambda *, deadline: scope_for(connection)
            )
            with patch("postgres.reconciliation_audit.run_command_transaction",
                       side_effect=lambda conn, op, *, deadline: op()) as transaction:
                if expected == "conflict":
                    with self.assertRaisesRegex(ValueError, "outcome conflict"):
                        audit(EVENT, deadline=deadline)
                else:
                    self.assertEqual(audit(EVENT, deadline=deadline), expected)
            transaction.assert_called_once()
            self.assertEqual(connection.calls[0][1], (REQUEST_ID, "not_observed"))
            self.assertIn("ON CONFLICT", connection.calls[0][0])
            if len(connection.calls) > 1:
                self.assertEqual(connection.calls[1][1], (REQUEST_ID,))

    def test_invalid_events_and_expired_budget_do_not_acquire(self):
        def no_lease(*, deadline):
            self.fail("invalid or expired audit must not acquire")
        with self.assertRaises(ValueError):
            SyntheticReconciliationAudit(None)
        audit = SyntheticReconciliationAudit(no_lease)
        for event in (
            None, {**EVENT, "event": "http_request"},
            {**EVENT, "request_id": "caller-secret"},
            {**EVENT, "outcome": "unknown-secret"},
            {**EVENT, "tenant": "secret"},
        ):
            with self.subTest(event=event), self.assertRaises(ValueError):
                audit(event, deadline=RequestDeadline(10, clock=lambda: 1))
        expired = RequestDeadline(1, clock=iter((1, 2)).__next__)
        with self.assertRaisesRegex(ApiError, "request_deadline_exceeded"):
            audit(EVENT, deadline=expired)

    def test_gateway_audits_only_reconciliation_after_leases_and_is_best_effort(self):
        active, recorded, events = [], [], []

        @contextmanager
        def scope(*, deadline=None):
            self.assertEqual(active, [])
            active.append(object())
            try:
                yield active[0]
            finally:
                active.pop()

        def audit(event, *, deadline):
            self.assertEqual(active, [])
            self.assertGreater(deadline.remaining(), 0)
            recorded.append(event)
            raise RuntimeError("synthetic audit sink secret")

        with self.assertRaises(ValueError):
            application(scope, verify, ISSUER, AUDIENCE, events.append,
                        reconciliation_audit="invalid")
        app = application(
            scope, verify, ISSUER, AUDIENCE, events.append,
            identity_clock=lambda: 1000, reconcile_unknown=True,
            reconciliation_audit=audit,
        )
        with patch.object(PostgresCorrectionStore, "correct",
                          side_effect=ApiError(503, "commit_outcome_unknown")), \
                patch.object(PostgresCorrectionStore, "outcome",
                             side_effect=ApiError(404, "correction_outcome_not_found")):
            response, body = self.request(
                app, "POST", COMMAND, payload=self.payload(), key="fix-secret",
            )
        self.assertEqual((response[0], body),
                         ("503 Service Unavailable", {"error": "commit_outcome_unknown"}))
        self.assertEqual(recorded, [{
            "event": "correction_reconciliation",
            "request_id": events[-1]["request_id"], "outcome": "not_observed",
        }])
        self.assertNotIn("secret", json.dumps(events))
        self.assertNotIn("secret", json.dumps(recorded))

        with patch.object(PostgresCorrectionStore, "correct",
                          return_value=({"ok": True}, True)):
            response, _ = self.request(
                app, "POST", COMMAND, payload=self.payload(), key="fix-secret",
            )
        self.assertEqual(response[0], "201 Created")
        self.assertEqual(len(recorded), 1)


@unittest.skipUnless(ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database")
class PostgresReconciliationAuditTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_audit_" + uuid.uuid4().hex
        self.admin = psycopg.connect(DSN, autocommit=True)
        self.admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.db = self.connect()
        apply_migrations(self.db)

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

    def test_durable_append_replay_conflict_and_database_guards(self):
        leases = []

        @contextmanager
        def scope(*, deadline):
            conn = self.connect()
            leases.append(conn)
            try:
                yield conn
            finally:
                conn.close()

        audit = SyntheticReconciliationAudit(scope)
        deadline = RequestDeadline(10)
        self.assertTrue(audit(EVENT, deadline=deadline))
        self.assertFalse(audit(EVENT, deadline=deadline))
        with self.assertRaisesRegex(ValueError, "outcome conflict"):
            audit({**EVENT, "outcome": "conflict"}, deadline=deadline)
        self.assertTrue(all(conn.closed for conn in leases))
        row = self.db.execute(
            """SELECT request_id, outcome, observed_at
                 FROM fuelops_correction_reconciliation_audit"""
        ).fetchone()
        self.assertEqual(row[:2], (REQUEST_ID, "not_observed"))
        self.assertIsNotNone(row[2])
        self.db.commit()
        for statement in (
            "UPDATE fuelops_correction_reconciliation_audit SET outcome = 'matched'",
            "DELETE FROM fuelops_correction_reconciliation_audit",
        ):
            with self.assertRaisesRegex(psycopg.Error, "append-only"):
                self.db.execute(statement)
            self.db.rollback()
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.db.execute(
                """INSERT INTO fuelops_correction_reconciliation_audit
                   (request_id, outcome) VALUES (%s, %s)""",
                ("bad-id", "matched"),
            )
        self.db.rollback()
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_correction_reconciliation_audit"
        ).fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
