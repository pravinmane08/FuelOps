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


    def test_ambiguous_audit_commit_observes_once_after_lease_release(self):
        deadline = RequestDeadline(10, clock=lambda: 1)
        first = FakeConnection([])
        fresh = FakeConnection([("not_observed",)])
        leases, opened, active = [], [], []

        @contextmanager
        def scope(*, deadline):
            self.assertEqual(active, [])
            connection = (first, fresh)[len(opened)]
            opened.append(connection)
            leases.append(("open", connection))
            active.append(connection)
            try:
                yield connection
            finally:
                active.pop()
                leases.append(("close", connection))

        audit = SyntheticReconciliationAudit(scope)
        with patch("postgres.reconciliation_audit.run_command_transaction",
                   side_effect=ApiError(503, "commit_outcome_unknown")) as write, \
                patch("postgres.reconciliation_audit.run_read_transaction",
                      side_effect=lambda conn, op, *, deadline: op()) as read:
            self.assertTrue(audit(EVENT, deadline=deadline))
        write.assert_called_once()
        read.assert_called_once()
        self.assertEqual(leases, [
            ("open", first), ("close", first), ("open", fresh), ("close", fresh),
        ])
        self.assertEqual(first.calls, [])
        self.assertEqual(len(fresh.calls), 1)
        self.assertNotIn("INSERT", fresh.calls[0][0])
        self.assertEqual(fresh.calls[0][1], (REQUEST_ID,))

    def test_ambiguous_audit_absence_conflict_nonfresh_and_deadline_fail_closed(self):
        for rows, same, expected in (
            ([None], False, "commit_outcome_unknown"),
            ([("conflict",)], False, "outcome conflict"),
            ([], True, "commit_outcome_unknown"),
        ):
            with self.subTest(expected=expected, same=same):
                first = FakeConnection([])
                fresh = first if same else FakeConnection(rows)
                opened = []

                @contextmanager
                def scope(*, deadline):
                    connection = (first, fresh)[len(opened)]
                    opened.append(connection)
                    yield connection

                audit = SyntheticReconciliationAudit(scope)
                with patch("postgres.reconciliation_audit.run_command_transaction",
                           side_effect=ApiError(503, "commit_outcome_unknown")) as write, \
                        patch("postgres.reconciliation_audit.run_read_transaction",
                              side_effect=lambda conn, op, *, deadline: op()) as read:
                    error = ValueError if expected == "outcome conflict" else ApiError
                    with self.assertRaisesRegex(error, expected):
                        audit(EVENT, deadline=RequestDeadline(10, clock=lambda: 1))
                write.assert_called_once()
                self.assertEqual(len(opened), 2)
                self.assertEqual(read.call_count, 0 if same else 1)
                self.assertEqual(len(fresh.calls), 0 if same else 1)
                if not same:
                    self.assertNotIn("INSERT", fresh.calls[0][0])

        opened = []

        @contextmanager
        def scope(*, deadline):
            opened.append(FakeConnection([]))
            yield opened[-1]

        # Construction, initial pre-lease check, then post-ambiguity check.
        deadline = RequestDeadline(1, clock=iter((1, 1, 2)).__next__)
        with patch("postgres.reconciliation_audit.run_command_transaction",
                   side_effect=ApiError(503, "commit_outcome_unknown")):
            with self.assertRaisesRegex(ApiError, "request_deadline_exceeded"):
                SyntheticReconciliationAudit(scope)(EVENT, deadline=deadline)
        self.assertEqual(len(opened), 1)

    def test_non_ambiguous_audit_failure_is_not_observed_or_retried(self):
        opened = []

        @contextmanager
        def scope(*, deadline):
            opened.append(FakeConnection([]))
            yield opened[-1]

        with patch("postgres.reconciliation_audit.run_command_transaction",
                   side_effect=ApiError(503, "transaction_lock_timeout")), \
                patch("postgres.reconciliation_audit.run_read_transaction") as read:
            with self.assertRaisesRegex(ApiError, "transaction_lock_timeout"):
                SyntheticReconciliationAudit(scope)(
                    EVENT, deadline=RequestDeadline(10, clock=lambda: 1),
                )
        self.assertEqual(len(opened), 1)
        read.assert_not_called()

@unittest.skipUnless(ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database")
class PostgresReconciliationAuditTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_audit_" + uuid.uuid4().hex
        self.admin = psycopg.connect(DSN, autocommit=True)
        self.admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.db = self.connect()
        apply_migrations(self.db, expected_schema=self.schema)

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


    def test_lost_audit_commit_acknowledgement_is_observed_on_fresh_connection(self):
        class LostCommitAcknowledgement:
            """Commit the synthetic audit, then lose the acknowledgement."""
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
                error = RuntimeError("synthetic audit transport secret")
                error.sqlstate = "08006"
                raise error

        leases = []
        opened = []

        @contextmanager
        def scope(*, deadline):
            conn = self.connect()
            pid = conn.info.backend_pid
            opened.append(conn)
            leases.append(("open", pid, conn))
            try:
                yield LostCommitAcknowledgement(conn) if len(opened) == 1 else conn
            finally:
                conn.close()
                leases.append(("close", pid, conn))

        audit = SyntheticReconciliationAudit(scope)
        self.assertTrue(audit(EVENT, deadline=RequestDeadline(10)))
        self.assertEqual([kind for kind, _, _ in leases],
                         ["open", "close", "open", "close"])
        self.assertNotEqual(leases[0][1], leases[2][1])
        self.assertTrue(all(conn.closed for _, _, conn in leases))
        self.assertEqual(self.db.execute(
            """SELECT request_id, outcome
                 FROM fuelops_correction_reconciliation_audit"""
        ).fetchall(), [(REQUEST_ID, "not_observed")])
        self.db.commit()
        # An explicit identical replay remains a no-op, not another insert.
        self.assertFalse(audit(EVENT, deadline=RequestDeadline(10)))
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_correction_reconciliation_audit"
        ).fetchone()[0], 1)

if __name__ == "__main__":
    unittest.main()
