"""Synthetic routed-alert review queue and append-only marker contracts."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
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
from postgres.reconciliation_delivery import (
    SyntheticReconciliationAlertConsumer, SyntheticReconciliationAlertSink,
)
from postgres.reconciliation_outbox import SyntheticReconciliationAlertOutbox
from postgres.reconciliation_review import (
    PENDING_REVIEW_SQL, REVIEW_EXISTS_SQL, REVIEW_SQL,
    SyntheticReconciliationAlertReview,
)
from postgres.reconciliation_route import SyntheticReconciliationAlertRouteSink
from postgres.request_deadline import RequestDeadline
from stock_api import ApiError

DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
ENTRY = {
    "event": "correction_reconciliation_alert_outbox",
    "outcome": "conflict", "count": 2, "window_seconds": 60,
    "window_start": "2026-01-01T00:00:00Z", "route": "security_review",
}


class Cursor:
    def __init__(self, result):
        self.result = result

    def fetchone(self):
        return self.result

    def fetchall(self):
        return self.result


class Connection:
    def __init__(self, results):
        self.results = iter(results)
        self.calls = []

    def execute(self, query, params):
        self.calls.append((query, params))
        return Cursor(next(self.results))


class ReviewTests(unittest.TestCase):
    def test_bounded_read_and_idempotent_review(self):
        deadline = RequestDeadline(10, clock=lambda: 1)
        conn = Connection([
            [("conflict", 60, START, 2, "security_review")],
            ("conflict",), None,
            ("security_review", "synthetic-tenant", "reviewer"),
        ])
        calls = []

        @contextmanager
        def scope(*, deadline):
            calls.append(deadline)
            yield conn

        review = SyntheticReconciliationAlertReview(scope)
        with patch("postgres.reconciliation_review.run_read_transaction",
                   side_effect=lambda connection, op, *, deadline: op()):
            self.assertEqual(review.pending(deadline=deadline, limit=1), [ENTRY])
        with patch("postgres.reconciliation_review.run_command_transaction",
                   side_effect=lambda connection, op, *, deadline: op()):
            self.assertTrue(review.review(
                ENTRY, deadline=deadline, reviewer_tenant="synthetic-tenant",
                reviewer_actor="reviewer",
            ))
            self.assertFalse(review.review(
                ENTRY, deadline=deadline, reviewer_tenant="synthetic-tenant",
                reviewer_actor="reviewer",
            ))
        key = ("conflict", 60, START, 2)
        self.assertEqual(conn.calls, [
            (PENDING_REVIEW_SQL, (1,)),
            (REVIEW_SQL, ("synthetic-tenant", "reviewer", *key, "security_review")),
            (REVIEW_SQL, ("synthetic-tenant", "reviewer", *key, "security_review")),
            (REVIEW_EXISTS_SQL, key),
        ])
        self.assertEqual(calls, [deadline] * 3)
        self.assertIn("LEFT JOIN", PENDING_REVIEW_SQL)
        self.assertIn("v.outcome IS NULL", PENDING_REVIEW_SQL)
        self.assertIn("ON CONFLICT", REVIEW_SQL)
        self.assertIn("c.threshold = %s", REVIEW_SQL)
        self.assertIn("r.route = %s", REVIEW_SQL)
        self.assertIn("reviewer_tenant", REVIEW_SQL)
        self.assertIn("reviewer_actor", REVIEW_SQL)
        self.assertNotIn("request_id", PENDING_REVIEW_SQL + REVIEW_SQL)


    def test_reviewer_identity_is_required_and_bound_to_first_marker(self):
        deadline = RequestDeadline(10, clock=lambda: 1)
        acquisitions = []

        @contextmanager
        def scope(*, deadline):
            acquisitions.append(deadline)
            yield Connection([])

        review = SyntheticReconciliationAlertReview(scope)
        for tenant, actor in (
            ("", "reviewer"), ("synthetic-tenant", "bad actor"),
            (None, "reviewer"), ("synthetic-tenant", None),
        ):
            with self.assertRaises(ValueError):
                review.review(
                    ENTRY, deadline=deadline, reviewer_tenant=tenant,
                    reviewer_actor=actor,
                )
        self.assertEqual(acquisitions, [])

        conn = Connection([
            ("conflict",), None, ("security_review", "tenant-a", "reviewer-a"),
            None, ("security_review", "tenant-a", "reviewer-a"),
        ])

        @contextmanager
        def attributed_scope(*, deadline):
            acquisitions.append(deadline)
            yield conn

        attributed = SyntheticReconciliationAlertReview(attributed_scope)
        with patch("postgres.reconciliation_review.run_command_transaction",
                   side_effect=lambda connection, op, *, deadline: op()):
            self.assertTrue(attributed.review(
                ENTRY, deadline=deadline, reviewer_tenant="tenant-a",
                reviewer_actor="reviewer-a",
            ))
            self.assertFalse(attributed.review(
                ENTRY, deadline=deadline, reviewer_tenant="tenant-a",
                reviewer_actor="reviewer-a",
            ))
            with self.assertRaisesRegex(ValueError, "conflicting reconciliation review identity"):
                attributed.review(
                    ENTRY, deadline=deadline, reviewer_tenant="tenant-b",
                    reviewer_actor="reviewer-b",
                )

        legacy_conn = Connection([None, ("security_review", None, None)])

        @contextmanager
        def legacy_scope(*, deadline):
            yield legacy_conn

        legacy = SyntheticReconciliationAlertReview(legacy_scope)
        with patch("postgres.reconciliation_review.run_command_transaction",
                   side_effect=lambda connection, op, *, deadline: op()):
            self.assertFalse(legacy.review(
                ENTRY, deadline=deadline, reviewer_tenant="synthetic-tenant",
                reviewer_actor="reviewer",
            ))

    def test_invalid_entries_results_deadlines_and_unknown_commit(self):
        deadline = RequestDeadline(10, clock=lambda: 1)
        acquisitions = []

        @contextmanager
        def scope(*, deadline):
            acquisitions.append(deadline)
            yield Connection([])

        review = SyntheticReconciliationAlertReview(scope)
        for limit in (True, 0, 101, 1.5):
            with self.assertRaises(ValueError):
                review.pending(deadline=deadline, limit=limit)
        for entry in (
            {**ENTRY, "route": "operations_review"},
            {**ENTRY, "route": "caller_selected"},
            {**ENTRY, "request_id": "not-allowed"},
            {key: value for key, value in ENTRY.items() if key != "route"},
        ):
            with self.assertRaises(ValueError):
                review.review(
                    entry, deadline=deadline, reviewer_tenant="synthetic-tenant",
                    reviewer_actor="reviewer",
                )
        self.assertEqual(acquisitions, [])
        ticks = iter((1, 2))
        expired = RequestDeadline(1, clock=ticks.__next__)
        with self.assertRaisesRegex(ApiError, "request_deadline_exceeded"):
            review.review(
                ENTRY, deadline=expired, reviewer_tenant="synthetic-tenant",
                reviewer_actor="reviewer",
            )
        self.assertEqual(acquisitions, [])
        with self.assertRaises(ValueError):
            SyntheticReconciliationAlertReview(None)

        @contextmanager
        def bad_scope(*, deadline):
            yield Connection([[("conflict", 60, START, 2, "operations_review")]])

        with patch("postgres.reconciliation_review.run_read_transaction",
                   side_effect=lambda connection, op, *, deadline: op()):
            with self.assertRaises(ValueError):
                SyntheticReconciliationAlertReview(bad_scope).pending(deadline=deadline)

        @contextmanager
        def conflict_scope(*, deadline):
            yield Connection([None, ("operations_review", "synthetic-tenant", "reviewer")])

        with patch("postgres.reconciliation_review.run_command_transaction",
                   side_effect=lambda connection, op, *, deadline: op()):
            with self.assertRaisesRegex(ValueError, "conflicting reconciliation review identity"):
                SyntheticReconciliationAlertReview(conflict_scope).review(
                    ENTRY, deadline=deadline, reviewer_tenant="synthetic-tenant",
                    reviewer_actor="reviewer",
                )
        with patch("postgres.reconciliation_review.run_command_transaction",
                   side_effect=ApiError(503, "commit_outcome_unknown")) as transaction:
            with self.assertRaisesRegex(ApiError, "commit_outcome_unknown"):
                review.review(
                    ENTRY, deadline=deadline, reviewer_tenant="synthetic-tenant",
                    reviewer_actor="reviewer",
                )
        transaction.assert_called_once()


@unittest.skipUnless(ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database")
class PostgresReviewTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_review_" + uuid.uuid4().hex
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

    def test_review_queue_concurrency_and_database_guards(self):
        leases = []

        @contextmanager
        def scope(*, deadline):
            conn = self.connect()
            leases.append(conn)
            try:
                yield conn
            finally:
                conn.close()

        for outcome in ("conflict", "conflict", "unavailable", "unavailable"):
            self.db.execute(
                """INSERT INTO fuelops_correction_reconciliation_audit
                   (request_id, outcome) VALUES (%s, %s)""",
                (uuid.uuid4().hex, outcome),
            )
        self.db.commit()
        deadline = RequestDeadline(20)
        claims = SyntheticReconciliationAlertClaims(scope, threshold=2, window_seconds=3600)
        outbox = SyntheticReconciliationAlertOutbox(scope)
        delivery = SyntheticReconciliationAlertSink(scope)
        route = SyntheticReconciliationAlertRouteSink(scope, delivery)
        consumer = SyntheticReconciliationAlertConsumer(outbox, route)
        self.assertEqual(len(claims.claim(deadline=deadline)), 2)
        review = SyntheticReconciliationAlertReview(scope)
        self.assertEqual(review.pending(deadline=deadline), [])
        self.assertEqual(consumer.run_once(deadline=deadline)["new_receipts"], 2)
        entries = review.pending(deadline=deadline, limit=1)
        self.assertEqual(len(entries), 1)
        first = entries[0]
        self.assertEqual(first["route"], "security_review")
        self.assertEqual(len(review.pending(deadline=deadline)), 2)
        barrier = threading.Barrier(2)

        def concurrent_review():
            barrier.wait(timeout=5)
            return review.review(
                first, deadline=deadline, reviewer_tenant="synthetic-tenant",
                reviewer_actor="reviewer",
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(concurrent_review) for _ in range(2)]
            results = [future.result(timeout=15) for future in futures]
        self.assertEqual(sorted(results), [False, True])
        self.assertFalse(review.review(
            first, deadline=deadline, reviewer_tenant="synthetic-tenant",
            reviewer_actor="reviewer",
        ))
        remaining = review.pending(deadline=deadline)
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["route"], "operations_review")
        with self.assertRaisesRegex(ValueError, "unknown reconciliation review entry"):
            review.review(
                {**remaining[0], "count": 3}, deadline=deadline,
                reviewer_tenant="synthetic-tenant", reviewer_actor="reviewer",
            )
        self.assertTrue(review.review(
            remaining[0], deadline=deadline, reviewer_tenant="synthetic-tenant",
            reviewer_actor="reviewer",
        ))
        self.assertEqual(review.pending(deadline=deadline), [])
        table = "fuelops_correction_alert_review"
        for statement in (
            "UPDATE " + table + " SET outcome = outcome",
            "UPDATE " + table + " SET reviewer_actor = 'other-reviewer'",
            "DELETE FROM " + table,
        ):
            with self.assertRaisesRegex(psycopg.Error, "append-only"):
                with self.db.transaction():
                    self.db.execute(statement)
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):
            with self.db.transaction():
                self.db.execute(
                    """INSERT INTO fuelops_correction_alert_review
                       (outcome, window_seconds, window_start)
                       VALUES ('non_fresh', 60, '2026-01-01T00:00:00Z')"""
                )
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_correction_alert_review"
        ).fetchone()[0], 2)
        self.assertEqual(self.db.execute(
            """SELECT reviewer_tenant, reviewer_actor
                 FROM fuelops_correction_alert_review
                ORDER BY outcome"""
        ).fetchall(), [
            ("synthetic-tenant", "reviewer"),
            ("synthetic-tenant", "reviewer"),
        ])
        self.db.commit()
        self.assertTrue(all(conn.closed for conn in leases))


if __name__ == "__main__":
    unittest.main()
