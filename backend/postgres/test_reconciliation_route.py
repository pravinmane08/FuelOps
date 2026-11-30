"""Synthetic fixed-route policy, idempotency and receipt ordering."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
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
from postgres.reconciliation_route import (
    ROUTES, ROUTE_EXISTS_SQL, ROUTE_SQL, SyntheticReconciliationAlertRouteSink,
)
from postgres.request_deadline import RequestDeadline
from stock_api import ApiError

DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)
ENTRY = {
    "event": "correction_reconciliation_alert_outbox",
    "outcome": "conflict", "count": 2, "window_seconds": 60,
    "window_start": "2026-01-01T00:00:00Z",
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


class RouteTests(unittest.TestCase):
    def test_fixed_policy_and_exact_idempotent_route(self):
        self.assertEqual(ROUTES, {
            "conflict": "security_review", "non_fresh": "security_review",
            "not_observed": "operations_review", "unavailable": "operations_review",
        })
        conn = FakeConnection([("security_review",), None, ("security_review",)])
        deadline = RequestDeadline(10, clock=lambda: 1)
        calls = []

        class Delivery:
            def deliver(self, entry, *, deadline):
                calls.append((entry, deadline))
                entry["outcome"] = "mutated"
                return True

        @contextmanager
        def scope(*, deadline):
            self.assertIs(deadline, test_deadline)
            yield conn

        test_deadline = deadline
        sink = SyntheticReconciliationAlertRouteSink(scope, Delivery())
        with patch("postgres.reconciliation_route.run_command_transaction",
                   side_effect=lambda connection, op, *, deadline: op()) as transaction:
            self.assertTrue(sink.deliver(ENTRY, deadline=deadline))
            self.assertFalse(sink.deliver(ENTRY, deadline=deadline))
        from datetime import datetime, timezone
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        key = ("conflict", 60, start, 2)
        self.assertEqual(conn.calls, [
            (ROUTE_SQL, ("security_review", *key)),
            (ROUTE_SQL, ("security_review", *key)),
            (ROUTE_EXISTS_SQL, key),
        ])
        self.assertEqual(transaction.call_count, 2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(ENTRY["outcome"], "conflict")
        self.assertIn("ON CONFLICT", ROUTE_SQL)
        self.assertIn("c.threshold = %s", ROUTE_SQL)
        self.assertNotIn("request_id", ROUTE_SQL)

    def test_failure_never_acknowledges_and_unknown_commit_is_not_replayed(self):
        deadline = RequestDeadline(10, clock=lambda: 1)
        conn = FakeConnection([None, ("operations_review",)])

        class Delivery:
            def __init__(self, result=True):
                self.result = result

            def deliver(self, entry, *, deadline):
                if isinstance(self.result, Exception):
                    raise self.result
                return self.result

        @contextmanager
        def scope(*, deadline):
            yield conn

        sink = SyntheticReconciliationAlertRouteSink(scope, Delivery())
        with patch("postgres.reconciliation_route.run_command_transaction",
                   side_effect=lambda connection, op, *, deadline: op()):
            with self.assertRaisesRegex(ValueError, "conflicting reconciliation route"):
                sink.deliver(ENTRY, deadline=deadline)
        for result in (None, 1, ApiError(503, "commit_outcome_unknown")):
            with self.subTest(result=result):
                sink = SyntheticReconciliationAlertRouteSink(scope, Delivery(result))
                with self.assertRaises((ValueError, ApiError)):
                    sink.deliver(ENTRY, deadline=deadline)
        with self.assertRaises(ValueError):
            sink.deliver({**ENTRY, "route": "caller-selected"}, deadline=deadline)
        with self.assertRaises(ValueError):
            SyntheticReconciliationAlertRouteSink(scope, None)

        class Outbox:
            def __init__(self):
                self.acks = []

            def pending(self, *, deadline, limit):
                return [dict(ENTRY)]

            def acknowledge(self, entry, *, deadline):
                self.acks.append(entry)
                return True

        outbox = Outbox()
        sink = SyntheticReconciliationAlertRouteSink(scope, Delivery())
        with patch("postgres.reconciliation_route.run_command_transaction",
                   side_effect=ApiError(503, "commit_outcome_unknown")) as transaction:
            with self.assertRaisesRegex(ApiError, "commit_outcome_unknown"):
                SyntheticReconciliationAlertConsumer(outbox, sink).run_once(deadline=deadline)
        transaction.assert_called_once()
        self.assertEqual(outbox.acks, [])

        ticks = iter((1, 2))
        expired = RequestDeadline(1, clock=ticks.__next__)
        with self.assertRaisesRegex(ApiError, "request_deadline_exceeded"):
            sink.deliver(ENTRY, deadline=expired)


@unittest.skipUnless(ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database")
class PostgresRouteTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_route_" + uuid.uuid4().hex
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

    def boundaries(self):
        leases = []

        @contextmanager
        def scope(*, deadline):
            conn = self.connect()
            leases.append(conn)
            try:
                yield conn
            finally:
                conn.close()

        for _ in range(2):
            self.db.execute(
                """INSERT INTO fuelops_correction_reconciliation_audit
                   (request_id, outcome) VALUES (%s, 'conflict')""",
                (uuid.uuid4().hex,),
            )
        self.db.commit()
        deadline = RequestDeadline(20)
        claims = SyntheticReconciliationAlertClaims(scope, threshold=2, window_seconds=3600)
        self.assertEqual(len(claims.claim(deadline=deadline)), 1)
        outbox = SyntheticReconciliationAlertOutbox(scope)
        delivery = SyntheticReconciliationAlertSink(scope)
        return deadline, outbox, SyntheticReconciliationAlertRouteSink(scope, delivery), leases

    def test_concurrent_route_confirmation_precedes_receipt(self):
        deadline, outbox, sink, leases = self.boundaries()
        barrier = threading.Barrier(2)

        class ConcurrentOutbox:
            def pending(self, *, deadline, limit):
                entries = outbox.pending(deadline=deadline, limit=limit)
                barrier.wait(timeout=5)
                return entries

            def acknowledge(self, entry, *, deadline):
                return outbox.acknowledge(entry, deadline=deadline)

        consumer = SyntheticReconciliationAlertConsumer(ConcurrentOutbox(), sink)
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(consumer.run_once, deadline=deadline) for _ in range(2)]
            results = [future.result(timeout=15) for future in futures]
        self.assertEqual(sum(r["observed"] for r in results), 2)
        self.assertEqual(sum(r["new_confirmations"] for r in results), 1)
        self.assertEqual(sum(r["new_receipts"] for r in results), 1)
        self.assertEqual(outbox.pending(deadline=deadline), [])
        self.assertEqual(self.db.execute(
            """SELECT outcome, route FROM fuelops_correction_alert_route"""
        ).fetchall(), [("conflict", "security_review")])
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_correction_reconciliation_alert_delivery"
        ).fetchone()[0], 1)
        self.db.commit()
        self.assertTrue(all(conn.closed for conn in leases))

    def test_route_failure_leaves_pending_and_replay_is_idempotent(self):
        deadline, outbox, sink, leases = self.boundaries()
        entry = outbox.pending(deadline=deadline)[0]

        class FailRoute:
            def deliver(self, entry, *, deadline):
                raise RuntimeError("synthetic route failure")

        with self.assertRaisesRegex(RuntimeError, "synthetic route failure"):
            SyntheticReconciliationAlertConsumer(outbox, FailRoute()).run_once(deadline=deadline)
        self.assertEqual(outbox.pending(deadline=deadline), [entry])
        self.assertTrue(sink.deliver(entry, deadline=deadline))
        self.assertFalse(sink.deliver(entry, deadline=deadline))
        self.assertEqual(SyntheticReconciliationAlertConsumer(outbox, sink).run_once(
            deadline=deadline)["new_confirmations"], 0)
        self.assertEqual(outbox.pending(deadline=deadline), [])
        table = "fuelops_correction_alert_route"
        for statement in ("UPDATE " + table + " SET route = route", "DELETE FROM " + table):
            with self.assertRaisesRegex(psycopg.Error, "append-only"):
                with self.db.transaction():
                    self.db.execute(statement)
        with self.assertRaises(psycopg.errors.CheckViolation):
            with self.db.transaction():
                self.db.execute(
                    """INSERT INTO fuelops_correction_alert_route
                       (outcome, window_seconds, window_start, route)
                       SELECT outcome, window_seconds, window_start, 'operations_review'
                         FROM fuelops_correction_reconciliation_alert_delivery"""
                )
        self.assertTrue(all(conn.closed for conn in leases))


if __name__ == "__main__":
    unittest.main()
