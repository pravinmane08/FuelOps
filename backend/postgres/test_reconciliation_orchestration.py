"""Synthetic explicit claim-and-consume orchestration contracts."""
from contextlib import contextmanager
import os
import unittest
import uuid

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
from postgres.reconciliation_orchestration import SyntheticReconciliationAlertRun
from postgres.reconciliation_outbox import SyntheticReconciliationAlertOutbox
from postgres.reconciliation_route import SyntheticReconciliationAlertRouteSink
from postgres.request_deadline import RequestDeadline
from stock_api import ApiError

DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)


def claim(outcome="conflict", count=2, window=3600):
    return {
        "event": "correction_reconciliation_aggregate_alert_claim",
        "outcome": outcome, "count": count, "window_seconds": window,
    }


def batch(observed=0, confirmations=0, receipts=0):
    return {
        "event": "correction_reconciliation_alert_delivery_batch",
        "observed": observed, "new_confirmations": confirmations,
        "new_receipts": receipts,
    }


class Claims:
    def __init__(self, results, calls):
        self.results = iter(results)
        self.calls = calls

    def claim(self, *, deadline):
        self.calls.append(("claim", deadline))
        result = next(self.results)
        if isinstance(result, Exception):
            raise result
        return result


class Consumer:
    def __init__(self, results, calls):
        self.results = iter(results)
        self.calls = calls

    def run_once(self, *, deadline, limit):
        self.calls.append(("consume", deadline, limit))
        result = next(self.results)
        if isinstance(result, Exception):
            raise result
        return result


class OrchestrationTests(unittest.TestCase):
    def test_one_deadline_order_and_bounded_summary(self):
        deadline = RequestDeadline(10, clock=lambda: 1)
        calls = []
        run = SyntheticReconciliationAlertRun(
            Claims([[claim(), claim("unavailable")]], calls),
            Consumer([batch(3, 2, 1)], calls),
        )
        self.assertEqual(run.run_once(deadline=deadline, limit=3), {
            "event": "correction_reconciliation_alert_run",
            "new_claims": 2, "observed": 3,
            "new_confirmations": 2, "new_receipts": 1,
        })
        self.assertEqual(calls, [("claim", deadline), ("consume", deadline, 3)])

    def test_no_new_claims_still_drains_pending_work(self):
        deadline = RequestDeadline(10, clock=lambda: 1)
        calls = []
        run = SyntheticReconciliationAlertRun(
            Claims([[], []], calls),
            Consumer([batch(1, 0, 1), batch()], calls),
        )
        self.assertEqual(run.run_once(deadline=deadline)["new_receipts"], 1)
        self.assertEqual(run.run_once(deadline=deadline), {
            "event": "correction_reconciliation_alert_run",
            "new_claims": 0, "observed": 0,
            "new_confirmations": 0, "new_receipts": 0,
        })

    def test_invalid_configuration_results_and_failures_stop_the_run(self):
        deadline = RequestDeadline(10, clock=lambda: 1)
        for limit in (True, 0, 101, 1.5):
            calls = []
            run = SyntheticReconciliationAlertRun(Claims([], calls), Consumer([], calls))
            with self.assertRaises(ValueError):
                run.run_once(deadline=deadline, limit=limit)
            self.assertEqual(calls, [])
        for claims in (
                [claim(), claim()], [claim(count=True)], [claim(window=0)],
                [claim("matched")], [{**claim(), "request_id": "not-allowed"}],
                [claim(), claim("unavailable", count=3)], "invalid"):
            calls = []
            run = SyntheticReconciliationAlertRun(
                Claims([claims], calls), Consumer([], calls),
            )
            with self.assertRaisesRegex(ValueError, "invalid reconciliation claim result"):
                run.run_once(deadline=deadline)
            self.assertEqual(calls, [("claim", deadline)])
        calls = []
        run = SyntheticReconciliationAlertRun(
            Claims([ApiError(503, "commit_outcome_unknown")], calls),
            Consumer([], calls),
        )
        with self.assertRaisesRegex(ApiError, "commit_outcome_unknown"):
            run.run_once(deadline=deadline)
        self.assertEqual(calls, [("claim", deadline)])
        calls = []
        run = SyntheticReconciliationAlertRun(
            Claims([[]], calls), Consumer([batch(1, 2, 0)], calls),
        )
        with self.assertRaisesRegex(ValueError, "invalid reconciliation batch result"):
            run.run_once(deadline=deadline, limit=1)
        self.assertEqual(calls, [("claim", deadline), ("consume", deadline, 1)])
        with self.assertRaises(ValueError):
            SyntheticReconciliationAlertRun(None, Consumer([], []))

    def test_expiry_between_claim_and_consume_does_not_start_consumer(self):
        ticks = iter((1, 1, 2))
        deadline = RequestDeadline(1, clock=ticks.__next__)
        calls = []
        run = SyntheticReconciliationAlertRun(
            Claims([[claim()]], calls), Consumer([], calls),
        )
        with self.assertRaisesRegex(ApiError, "request_deadline_exceeded"):
            run.run_once(deadline=deadline)
        self.assertEqual(calls, [("claim", deadline)])


@unittest.skipUnless(ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database")
class PostgresOrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_run_" + uuid.uuid4().hex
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

    def test_failed_consumer_leaves_claims_pending_for_explicit_recovery(self):
        leases = []

        @contextmanager
        def scope(*, deadline):
            conn = self.connect()
            leases.append(conn)
            try:
                yield conn
            finally:
                conn.close()

        for outcome in ("conflict", "conflict", "unavailable", "unavailable", "matched"):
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

        class FailedRoute:
            def deliver(self, entry, *, deadline):
                raise RuntimeError("synthetic route failure")

        failed = SyntheticReconciliationAlertRun(
            claims, SyntheticReconciliationAlertConsumer(outbox, FailedRoute()),
        )
        with self.assertRaisesRegex(RuntimeError, "synthetic route failure"):
            failed.run_once(deadline=deadline, limit=10)
        self.assertEqual(len(outbox.pending(deadline=deadline)), 2)

        route = SyntheticReconciliationAlertRouteSink(scope, delivery)
        run = SyntheticReconciliationAlertRun(
            claims, SyntheticReconciliationAlertConsumer(outbox, route),
        )
        self.assertEqual(run.run_once(deadline=deadline, limit=10), {
            "event": "correction_reconciliation_alert_run",
            "new_claims": 0, "observed": 2,
            "new_confirmations": 2, "new_receipts": 2,
        })
        self.assertEqual(run.run_once(deadline=deadline, limit=10), {
            "event": "correction_reconciliation_alert_run",
            "new_claims": 0, "observed": 0,
            "new_confirmations": 0, "new_receipts": 0,
        })
        self.assertEqual(outbox.pending(deadline=deadline), [])
        self.assertEqual(self.db.execute(
            """SELECT outcome, route FROM fuelops_correction_alert_route
               ORDER BY outcome"""
        ).fetchall(), [
            ("conflict", "security_review"),
            ("unavailable", "operations_review"),
        ])
        self.db.commit()
        self.assertTrue(all(conn.closed for conn in leases))


if __name__ == "__main__":
    unittest.main()
