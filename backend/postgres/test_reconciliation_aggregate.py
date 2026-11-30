"""Synthetic cross-worker reconciliation aggregation contracts."""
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

from postgres.migrate import apply_migrations
from postgres.reconciliation_aggregate import (
    AGGREGATE_SQL, SyntheticReconciliationAggregate,
)
from postgres.reconciliation_audit import SyntheticReconciliationAudit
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


class ReconciliationAggregateTests(unittest.TestCase):
    def test_configuration_and_expiry_fail_before_acquisition(self):
        def no_lease(*, deadline):
            self.fail("invalid or expired aggregate must not acquire")

        for kwargs in (
            {"threshold": 0}, {"threshold": True}, {"threshold": 1001},
            {"window_seconds": 0}, {"window_seconds": True},
            {"window_seconds": float("nan")}, {"window_seconds": 3601},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                SyntheticReconciliationAggregate(no_lease, **kwargs)
        with self.assertRaises(ValueError):
            SyntheticReconciliationAggregate(None)
        aggregate = SyntheticReconciliationAggregate(no_lease)
        expired = RequestDeadline(1, clock=iter((1, 2)).__next__)
        with self.assertRaisesRegex(ApiError, "request_deadline_exceeded"):
            aggregate.alerts(deadline=expired)

    def test_one_bounded_read_returns_only_fixed_saturated_candidates(self):
        connection = FakeConnection([
            ("unavailable", 1000000), ("matched", 99),
        ])
        # A real query excludes matched; reject unexpected database output
        # rather than silently accepting a changed query/schema contract.
        active = []
        @contextmanager
        def scope(*, deadline):
            active.append(deadline)
            try:
                yield connection
            finally:
                active.pop()

        deadline = RequestDeadline(10, clock=lambda: 1)
        aggregate = SyntheticReconciliationAggregate(scope, threshold=2, window_seconds=30)
        with patch("postgres.reconciliation_aggregate.run_read_transaction",
                   side_effect=lambda conn, op, *, deadline: op()) as transaction:
            with self.assertRaisesRegex(ValueError, "invalid reconciliation aggregate"):
                aggregate.alerts(deadline=deadline)
            connection.rows = [("unavailable", 1000000), ("conflict", 2),
                               ("not_observed", 1)]
            result = aggregate.alerts(deadline=deadline)
        self.assertEqual(result, [
            {"event": "correction_reconciliation_aggregate_alert",
             "outcome": "conflict", "count": 2, "window_seconds": 30},
            {"event": "correction_reconciliation_aggregate_alert",
             "outcome": "unavailable", "count": 2, "window_seconds": 30},
        ])
        self.assertEqual(active, [])
        self.assertEqual(transaction.call_count, 2)
        self.assertEqual(connection.calls, [(AGGREGATE_SQL, (30,))] * 2)
        self.assertIn("transaction_timestamp()", AGGREGATE_SQL)
        self.assertIn("GROUP BY outcome", AGGREGATE_SQL)
        self.assertNotIn("request_id", AGGREGATE_SQL)
        self.assertNotIn("secret", json.dumps(result))
        for forbidden in ("INSERT", "UPDATE", "DELETE", "FOR UPDATE"):
            self.assertNotIn(forbidden, AGGREGATE_SQL.upper())

    def test_invalid_database_results_fail_closed_without_leaking_values(self):
        deadline = RequestDeadline(10, clock=lambda: 1)
        for rows in (
            [("conflict", 1), ("conflict", 2)],
            [("secret-outcome", 1)], [("matched", 1)],
            [("conflict", 0)], [("conflict", True)],
            [("conflict", -1)], [("conflict", "2")],
            [("conflict", 1, "secret")], [None],
        ):
            connection = FakeConnection(rows)
            @contextmanager
            def scope(*, deadline):
                yield connection
            aggregate = SyntheticReconciliationAggregate(scope)
            with self.subTest(rows=rows), patch(
                    "postgres.reconciliation_aggregate.run_read_transaction",
                    side_effect=lambda conn, op, *, deadline: op()):
                with self.assertRaisesRegex(ValueError, "invalid reconciliation aggregate") as caught:
                    aggregate.alerts(deadline=deadline)
                self.assertNotIn("secret", str(caught.exception))


@unittest.skipUnless(ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database")
class PostgresReconciliationAggregateTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_aggregate_" + uuid.uuid4().hex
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

    def test_two_worker_audits_are_aggregated_without_request_identity(self):
        leases = []
        @contextmanager
        def scope(*, deadline):
            conn = self.connect()
            leases.append(conn)
            try:
                yield conn
            finally:
                conn.close()

        # Two independent synthetic worker sinks write to the same audit
        # table. The aggregate sees committed facts, not process-local state.
        workers = [SyntheticReconciliationAudit(scope) for _ in range(2)]
        deadline = RequestDeadline(10)
        for worker, outcome in (
            (workers[0], "not_observed"), (workers[1], "not_observed"),
            (workers[0], "conflict"), (workers[1], "matched"),
        ):
            self.assertTrue(worker({
                "event": "correction_reconciliation",
                "request_id": uuid.uuid4().hex,
                "outcome": outcome,
            }, deadline=deadline))

        # An older synthetic fact and a future fact are outside the database
        # transaction-time window and cannot contribute to the candidate.
        self.db.execute(
            """INSERT INTO fuelops_correction_reconciliation_audit
               (request_id, outcome, observed_at) VALUES
               (%s, 'conflict', transaction_timestamp() - interval '2 hours'),
               (%s, 'unavailable', transaction_timestamp() + interval '2 hours')""",
            (uuid.uuid4().hex, uuid.uuid4().hex),
        )
        self.db.commit()
        aggregate = SyntheticReconciliationAggregate(scope, threshold=2, window_seconds=60)
        result = aggregate.alerts(deadline=deadline)
        self.assertEqual(result, [{
            "event": "correction_reconciliation_aggregate_alert",
            "outcome": "not_observed", "count": 2, "window_seconds": 60,
        }])
        self.assertTrue(all(conn.closed for conn in leases))
        self.assertEqual(len(leases), 5)
        self.assertNotIn("request_id", json.dumps(result))
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_correction_reconciliation_audit"
        ).fetchone()[0], 6)
        self.db.commit()


if __name__ == "__main__":
    unittest.main()
