"""Synthetic durable reconciliation alert handoff and receipt contracts."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
import threading
import unittest
import uuid
from unittest.mock import patch

try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None

from postgres.migrate import apply_migrations
from postgres.reconciliation_claim import SyntheticReconciliationAlertClaims
from postgres.reconciliation_outbox import (
    ACK_EXISTS_SQL, ACK_SQL, PENDING_SQL, SyntheticReconciliationAlertOutbox,
)
from postgres.request_deadline import RequestDeadline
from stock_api import ApiError

DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
ENTRY = {
    "event": "correction_reconciliation_alert_outbox",
    "outcome": "conflict", "count": 2, "window_seconds": 60,
    "window_start": "2026-01-01T00:00:00Z",
}


class Cursor:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows


class FakeConnection:
    def __init__(self, results):
        self.results = iter(results)
        self.calls = []

    def execute(self, query, params):
        self.calls.append((query, params))
        return Cursor(next(self.results))


class ReconciliationOutboxTests(unittest.TestCase):
    def test_pending_is_bounded_validated_and_read_only(self):
        conn = FakeConnection([[
            ("conflict", 60, START, 2), ("unavailable", 60, START, 3),
        ]])
        leases = []

        @contextmanager
        def scope(*, deadline):
            leases.append(("open", deadline))
            try:
                yield conn
            finally:
                leases.append(("close", deadline))

        deadline = RequestDeadline(10, clock=lambda: 1)
        outbox = SyntheticReconciliationAlertOutbox(scope)
        with patch("postgres.reconciliation_outbox.run_read_transaction",
                   side_effect=lambda connection, op, *, deadline: op()) as transaction:
            result = outbox.pending(deadline=deadline, limit=2)
        self.assertEqual(result[0], ENTRY)
        self.assertEqual(result[1]["outcome"], "unavailable")
        self.assertEqual(conn.calls, [(PENDING_SQL, (2,))])
        self.assertIn("LEFT JOIN", PENDING_SQL)
        self.assertIn("ORDER BY", PENDING_SQL)
        self.assertNotIn("request_id", PENDING_SQL)
        self.assertNotIn("INSERT", PENDING_SQL)
        self.assertEqual(leases, [("open", deadline), ("close", deadline)])
        transaction.assert_called_once_with(conn, unittest.mock.ANY, deadline=deadline)
        self.assertNotIn("secret", json.dumps(result))

    def test_ack_is_explicit_idempotent_and_bound_to_exact_entry(self):
        conn = FakeConnection([("conflict",), None, (1,), None, None])
        deadline = RequestDeadline(10, clock=lambda: 1)
        outbox = SyntheticReconciliationAlertOutbox(lambda *, deadline: scope_for(conn))
        with patch("postgres.reconciliation_outbox.run_command_transaction",
                   side_effect=lambda connection, op, *, deadline: op()) as transaction:
            self.assertTrue(outbox.acknowledge(ENTRY, deadline=deadline))
            self.assertFalse(outbox.acknowledge(ENTRY, deadline=deadline))
            with self.assertRaisesRegex(ValueError, "unknown reconciliation outbox entry"):
                outbox.acknowledge(ENTRY, deadline=deadline)
        key = ("conflict", 60, START, 2)
        self.assertEqual(conn.calls, [
            (ACK_SQL, key), (ACK_SQL, key), (ACK_EXISTS_SQL, key),
            (ACK_SQL, key), (ACK_EXISTS_SQL, key),
        ])
        self.assertEqual(transaction.call_count, 3)
        self.assertIn("ON CONFLICT", ACK_SQL)
        self.assertIn("c.threshold = %s", ACK_SQL)

    def test_invalid_inputs_results_expiry_and_unknown_commit_fail_closed(self):
        def no_lease(*, deadline):
            self.fail("invalid or expired work must not acquire")

        with self.assertRaises(ValueError):
            SyntheticReconciliationAlertOutbox(None)
        outbox = SyntheticReconciliationAlertOutbox(no_lease)
        deadline = RequestDeadline(10, clock=lambda: 1)
        for limit in (0, 101, True, 1.5):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                outbox.pending(deadline=deadline, limit=limit)
        for entry in (
            None, {**ENTRY, "event": "other"}, {**ENTRY, "outcome": "matched"},
            {**ENTRY, "count": True}, {**ENTRY, "window_seconds": 0},
            {**ENTRY, "window_start": "2026-01-01T00:00:01Z"},
            {**ENTRY, "window_start": "2026-02-30T00:00:00Z"},
            {**ENTRY, "window_start": "2026-01-01T00:00:00+00:00"},
            {**ENTRY, "secret": "secret"},
        ):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                outbox.acknowledge(entry, deadline=deadline)
        expired = RequestDeadline(1, clock=iter((1, 2)).__next__)
        with self.assertRaisesRegex(ApiError, "request_deadline_exceeded"):
            outbox.pending(deadline=expired)

        for rows in (
            [("matched", 60, START, 2)], [("conflict", 60, START, 0)],
            [("conflict", 60, START, 2)] * 2,
            [("conflict", 60, "secret", 2)], [("conflict", 60, START)],
        ):
            conn = FakeConnection([rows])
            outbox = SyntheticReconciliationAlertOutbox(lambda *, deadline: scope_for(conn))
            with self.subTest(rows=rows), patch(
                    "postgres.reconciliation_outbox.run_read_transaction",
                    side_effect=lambda connection, op, *, deadline: op()):
                with self.assertRaises(ValueError) as caught:
                    outbox.pending(deadline=deadline, limit=1)
                self.assertNotIn("secret", str(caught.exception))

        conn = FakeConnection([])
        opened = []

        @contextmanager
        def scope(*, deadline):
            opened.append(deadline)
            yield conn

        outbox = SyntheticReconciliationAlertOutbox(scope)
        with patch("postgres.reconciliation_outbox.run_command_transaction",
                   side_effect=ApiError(503, "commit_outcome_unknown")) as transaction:
            with self.assertRaisesRegex(ApiError, "commit_outcome_unknown"):
                outbox.acknowledge(ENTRY, deadline=deadline)
        self.assertEqual(opened, [deadline])
        transaction.assert_called_once()
        self.assertEqual(conn.calls, [])


@contextmanager
def scope_for(connection):
    yield connection


@unittest.skipUnless(ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database")
class PostgresReconciliationOutboxTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_outbox_" + uuid.uuid4().hex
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

    def test_claim_handoff_pending_retry_and_concurrent_receipt(self):
        for outcome in ("conflict", "conflict", "not_observed", "not_observed", "matched"):
            self.db.execute(
                """INSERT INTO fuelops_correction_reconciliation_audit
                   (request_id, outcome) VALUES (%s, %s)""",
                (uuid.uuid4().hex, outcome),
            )
        self.db.commit()
        leases = []
        barrier = threading.Barrier(2)

        @contextmanager
        def scope(*, deadline):
            conn = self.connect()
            leases.append(conn)
            try:
                yield conn
            finally:
                conn.close()

        deadline = RequestDeadline(20)
        claims = SyntheticReconciliationAlertClaims(scope, threshold=2, window_seconds=3600)
        self.assertEqual(len(claims.claim(deadline=deadline)), 2)
        outbox = SyntheticReconciliationAlertOutbox(scope)
        pending = outbox.pending(deadline=deadline)
        self.assertEqual([entry["outcome"] for entry in pending], ["conflict", "not_observed"])
        self.assertEqual(outbox.pending(deadline=deadline, limit=1), pending[:1])
        self.assertEqual(outbox.pending(deadline=deadline), pending)
        self.assertTrue(all(set(entry) == {
            "event", "outcome", "count", "window_seconds", "window_start",
        } for entry in pending))
        self.assertNotIn("request_id", json.dumps(pending))
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_correction_reconciliation_alert_outbox"
        ).fetchone()[0], 2)
        self.db.commit()

        # A claim rolled back before commit cannot leave an orphan handoff.
        self.db.execute(
            """INSERT INTO fuelops_correction_reconciliation_alert_claim
               (outcome, window_seconds, window_start, threshold)
               VALUES ('unavailable', 60,
                       date_trunc('minute', transaction_timestamp()), 1)"""
        )
        self.db.rollback()
        self.assertEqual(outbox.pending(deadline=deadline), pending)

        with self.assertRaisesRegex(ValueError, "unknown reconciliation outbox entry"):
            outbox.acknowledge({**pending[0], "count": 3}, deadline=deadline)

        def acknowledge():
            barrier.wait(timeout=5)
            return outbox.acknowledge(pending[0], deadline=deadline)

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(acknowledge) for _ in range(2)]
            results = [future.result(timeout=15) for future in futures]
        self.assertEqual(sorted(results), [False, True])
        self.assertFalse(outbox.acknowledge(pending[0], deadline=deadline))
        self.assertEqual(outbox.pending(deadline=deadline), pending[1:])
        self.assertTrue(outbox.acknowledge(pending[1], deadline=deadline))
        self.assertEqual(outbox.pending(deadline=deadline), [])
        self.assertTrue(all(conn.closed for conn in leases))
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_correction_reconciliation_alert_receipt"
        ).fetchone()[0], 2)
        self.db.commit()
        for table in (
            "fuelops_correction_reconciliation_alert_outbox",
            "fuelops_correction_reconciliation_alert_receipt",
        ):
            for operation in ("UPDATE " + table + " SET outcome = outcome",
                              "DELETE FROM " + table):
                with self.assertRaisesRegex(psycopg.Error, "append-only"):
                    with self.db.transaction():
                        self.db.execute(operation)
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):
            with self.db.transaction():
                self.db.execute(
                    """INSERT INTO fuelops_correction_reconciliation_alert_receipt
                       (outcome, window_seconds, window_start)
                       VALUES ('non_fresh', 60, transaction_timestamp())"""
                )


if __name__ == "__main__":
    unittest.main()
