"""Synthetic cross-worker reconciliation alert claim contracts."""
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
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
from postgres.reconciliation_claim import CLAIM_SQL, SyntheticReconciliationAlertClaims
from postgres.request_deadline import RequestDeadline
from stock_api import ApiError

DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)


class Cursor:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


class FakeConnection:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def execute(self, query, params):
        self.calls.append((query, params))
        return Cursor(self.rows)


class ReconciliationClaimTests(unittest.TestCase):
    def test_configuration_and_expiry_fail_before_acquisition(self):
        def no_lease(*, deadline):
            self.fail("invalid or expired claim must not acquire")

        for kwargs in (
            {"threshold": 0}, {"threshold": True}, {"threshold": 1001},
            {"window_seconds": 0}, {"window_seconds": True},
            {"window_seconds": 1.5}, {"window_seconds": 3601},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                SyntheticReconciliationAlertClaims(no_lease, **kwargs)
        with self.assertRaises(ValueError):
            SyntheticReconciliationAlertClaims(None)
        claims = SyntheticReconciliationAlertClaims(no_lease)
        expired = RequestDeadline(1, clock=iter((1, 2)).__next__)
        with self.assertRaisesRegex(ApiError, "request_deadline_exceeded"):
            claims.claim(deadline=expired)

    def test_one_atomic_write_returns_only_fixed_new_claims(self):
        connection = FakeConnection([("unavailable",), ("conflict",)])
        active = []

        @contextmanager
        def scope(*, deadline):
            active.append(deadline)
            try:
                yield connection
            finally:
                active.pop()

        deadline = RequestDeadline(10, clock=lambda: 1)
        claims = SyntheticReconciliationAlertClaims(scope, threshold=2, window_seconds=30)
        with patch("postgres.reconciliation_claim.run_command_transaction",
                   side_effect=lambda conn, op, *, deadline: op()) as transaction:
            result = claims.claim(deadline=deadline)
        self.assertEqual(result, [
            {"event": "correction_reconciliation_aggregate_alert_claim",
             "outcome": "conflict", "count": 2, "window_seconds": 30},
            {"event": "correction_reconciliation_aggregate_alert_claim",
             "outcome": "unavailable", "count": 2, "window_seconds": 30},
        ])
        self.assertEqual(active, [])
        transaction.assert_called_once_with(connection, unittest.mock.ANY, deadline=deadline)
        self.assertEqual(connection.calls, [(CLAIM_SQL, (30, 2))])
        self.assertIn("transaction_timestamp()", CLAIM_SQL)
        self.assertIn("GROUP BY", CLAIM_SQL)
        self.assertIn("ON CONFLICT", CLAIM_SQL)
        self.assertIn("DO NOTHING", CLAIM_SQL)
        self.assertNotIn("request_id", CLAIM_SQL)
        self.assertNotIn("secret", json.dumps(result))

    def test_invalid_results_and_unknown_commit_do_not_emit_or_retry(self):
        deadline = RequestDeadline(10, clock=lambda: 1)
        for rows in (
            [("conflict",), ("conflict",)], [("matched",)],
            [("secret-outcome",)], [(None,)], [("conflict", "secret")], [None],
        ):
            connection = FakeConnection(rows)

            @contextmanager
            def scope(*, deadline):
                yield connection

            claims = SyntheticReconciliationAlertClaims(scope)
            with self.subTest(rows=rows), patch(
                    "postgres.reconciliation_claim.run_command_transaction",
                    side_effect=lambda conn, op, *, deadline: op()):
                with self.assertRaisesRegex(ValueError, "invalid reconciliation alert claim") as caught:
                    claims.claim(deadline=deadline)
                self.assertNotIn("secret", str(caught.exception))

        connection = FakeConnection([])
        leases = []

        @contextmanager
        def scope(*, deadline):
            leases.append("acquired")
            yield connection

        claims = SyntheticReconciliationAlertClaims(scope)
        with patch("postgres.reconciliation_claim.run_command_transaction",
                   side_effect=ApiError(503, "commit_outcome_unknown")) as transaction:
            with self.assertRaisesRegex(ApiError, "commit_outcome_unknown"):
                claims.claim(deadline=deadline)
        self.assertEqual(leases, ["acquired"])
        self.assertEqual(transaction.call_count, 1)
        self.assertEqual(connection.calls, [])


@unittest.skipUnless(ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database")
class PostgresReconciliationClaimTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_claim_" + uuid.uuid4().hex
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

    def test_two_workers_claim_once_and_database_facts_are_immutable(self):
        for outcome in ("conflict", "conflict", "not_observed", "not_observed",
                        "unavailable", "matched"):
            self.db.execute(
                """INSERT INTO fuelops_correction_reconciliation_audit
                   (request_id, outcome) VALUES (%s, %s)""",
                (uuid.uuid4().hex, outcome),
            )
        # Neither an old nor a future fact may qualify an outcome.
        self.db.execute(
            """INSERT INTO fuelops_correction_reconciliation_audit
               (request_id, outcome, observed_at) VALUES
               (%s, 'unavailable', transaction_timestamp() - interval '2 hours'),
               (%s, 'non_fresh', transaction_timestamp() + interval '2 hours')""",
            (uuid.uuid4().hex, uuid.uuid4().hex),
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

        workers = [
            SyntheticReconciliationAlertClaims(scope, threshold=2, window_seconds=3600)
            for _ in range(2)
        ]
        deadline = RequestDeadline(20)

        def claim(worker):
            barrier.wait(timeout=5)
            return worker.claim(deadline=deadline)

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(claim, worker) for worker in workers]
            results = [future.result(timeout=15) for future in futures]
        self.assertEqual(sorted(len(result) for result in results), [0, 2])
        winner = next(result for result in results if result)
        self.assertEqual([item["outcome"] for item in winner], ["conflict", "not_observed"])
        self.assertTrue(all(set(item) == {
            "event", "outcome", "count", "window_seconds",
        } for item in winner))
        self.assertEqual(workers[0].claim(deadline=deadline), [])
        self.assertTrue(all(conn.closed for conn in leases))
        self.assertEqual(len(leases), 3)
        self.assertEqual(self.db.execute(
            "SELECT outcome, threshold, window_seconds FROM "
            "fuelops_correction_reconciliation_alert_claim ORDER BY outcome"
        ).fetchall(), [("conflict", 2, 3600), ("not_observed", 2, 3600)])
        self.db.commit()

        # A changed threshold cannot duplicate an already claimed outcome in
        # the same window; a different configured window is a distinct key.
        lower = SyntheticReconciliationAlertClaims(scope, threshold=1, window_seconds=3600)
        self.assertEqual([item["outcome"] for item in lower.claim(deadline=deadline)],
                         ["unavailable"])
        other_window = SyntheticReconciliationAlertClaims(scope, threshold=2, window_seconds=1800)
        self.assertEqual([item["outcome"] for item in other_window.claim(deadline=deadline)],
                         ["conflict", "not_observed"])

        for statement in (
            "UPDATE fuelops_correction_reconciliation_alert_claim SET threshold = 1",
            "DELETE FROM fuelops_correction_reconciliation_alert_claim",
        ):
            with self.assertRaisesRegex(psycopg.Error, "append-only"):
                with self.db.transaction():
                    self.db.execute(statement)
        for statement in (
            """INSERT INTO fuelops_correction_reconciliation_alert_claim
               (outcome, window_seconds, window_start, threshold)
               VALUES ('matched', 3600, transaction_timestamp(), 2)""",
            """INSERT INTO fuelops_correction_reconciliation_alert_claim
               (outcome, window_seconds, window_start, threshold)
               VALUES ('conflict', 0, transaction_timestamp(), 2)""",
            """INSERT INTO fuelops_correction_reconciliation_alert_claim
               (outcome, window_seconds, window_start, threshold)
               VALUES ('conflict', 60, transaction_timestamp() + interval '2 hours', 2)""",
        ):
            with self.assertRaises(psycopg.Error):
                with self.db.transaction():
                    self.db.execute(statement)


if __name__ == "__main__":
    unittest.main()
