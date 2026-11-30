"""Synthetic idempotent alert sink and one-shot consumer contracts."""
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
    DELIVER_EXISTS_SQL, DELIVER_SQL, SyntheticReconciliationAlertConsumer,
    SyntheticReconciliationAlertSink,
)
from postgres.reconciliation_outbox import SyntheticReconciliationAlertOutbox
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


class ReconciliationDeliveryTests(unittest.TestCase):
    def test_sink_confirms_new_or_existing_exact_entry(self):
        conn = FakeConnection([("conflict",), None, (1,), None, None])
        deadline = RequestDeadline(10, clock=lambda: 1)
        leases = []

        @contextmanager
        def scope(*, deadline):
            leases.append(deadline)
            yield conn

        sink = SyntheticReconciliationAlertSink(scope)
        with patch("postgres.reconciliation_delivery.run_command_transaction",
                   side_effect=lambda connection, op, *, deadline: op()) as transaction:
            self.assertTrue(sink.deliver(ENTRY, deadline=deadline))
            self.assertFalse(sink.deliver(ENTRY, deadline=deadline))
            with self.assertRaisesRegex(ValueError, "unknown reconciliation outbox entry"):
                sink.deliver(ENTRY, deadline=deadline)
        key = ("conflict", 60, START, 2)
        self.assertEqual(conn.calls, [
            (DELIVER_SQL, key), (DELIVER_SQL, key), (DELIVER_EXISTS_SQL, key),
            (DELIVER_SQL, key), (DELIVER_EXISTS_SQL, key),
        ])
        self.assertEqual(leases, [deadline] * 3)
        self.assertEqual(transaction.call_count, 3)
        self.assertIn("ON CONFLICT", DELIVER_SQL)
        self.assertIn("c.threshold = %s", DELIVER_SQL)
        self.assertNotIn("request_id", DELIVER_SQL)

    def test_consumer_orders_confirmation_before_receipt_and_bounds_batch(self):
        deadline = RequestDeadline(10, clock=lambda: 1)
        calls = []

        class Outbox:
            def pending(self, *, deadline, limit):
                calls.append(("pending", deadline, limit))
                return [dict(ENTRY), {**ENTRY, "outcome": "unavailable"}]

            def acknowledge(self, entry, *, deadline):
                calls.append(("ack", entry.copy(), deadline))
                return entry["outcome"] == "conflict"

        class Sink:
            def deliver(self, entry, *, deadline):
                calls.append(("deliver", entry.copy(), deadline))
                result = entry["outcome"] == "conflict"
                entry["outcome"] = "mutated-by-sink"
                return result

        consumer = SyntheticReconciliationAlertConsumer(Outbox(), Sink())
        self.assertEqual(consumer.run_once(deadline=deadline, limit=2), {
            "event": "correction_reconciliation_alert_delivery_batch",
            "observed": 2, "new_confirmations": 1, "new_receipts": 1,
        })
        self.assertEqual([call[0] for call in calls],
                         ["pending", "deliver", "ack", "deliver", "ack"])
        self.assertEqual(calls[2][1], ENTRY)
        self.assertEqual(calls[4][1]["outcome"], "unavailable")
        self.assertTrue(all(call[-1] is deadline for call in calls[1:]))
        for limit in (0, 101, True, 1.5):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                consumer.run_once(deadline=deadline, limit=limit)

    def test_failure_invalid_confirmation_and_expiry_never_acknowledge(self):
        class Outbox:
            def __init__(self):
                self.acks = []

            def pending(self, *, deadline, limit):
                return [dict(ENTRY)]

            def acknowledge(self, entry, *, deadline):
                self.acks.append(entry)
                return True

        class Sink:
            def __init__(self, result):
                self.result = result

            def deliver(self, entry, *, deadline):
                if isinstance(self.result, Exception):
                    raise self.result
                return self.result

        for result in (None, 1, ApiError(503, "commit_outcome_unknown")):
            outbox = Outbox()
            consumer = SyntheticReconciliationAlertConsumer(outbox, Sink(result))
            with self.subTest(result=result), self.assertRaises((ValueError, ApiError)):
                consumer.run_once(deadline=RequestDeadline(10, clock=lambda: 1))
            self.assertEqual(outbox.acks, [])

        ticks = iter((1, 1, 1, 2))
        deadline = RequestDeadline(1, clock=ticks.__next__)
        outbox = Outbox()
        consumer = SyntheticReconciliationAlertConsumer(outbox, Sink(True))
        with self.assertRaisesRegex(ApiError, "request_deadline_exceeded"):
            consumer.run_once(deadline=deadline)
        self.assertEqual(outbox.acks, [])

        with self.assertRaises(ValueError):
            SyntheticReconciliationAlertConsumer(None, Sink(True))
        sink = SyntheticReconciliationAlertSink(lambda *, deadline: scope_for(None))
        with self.assertRaises(ValueError):
            sink.deliver({**ENTRY, "secret": "secret"}, deadline=RequestDeadline(10))
        conn = FakeConnection([])
        sink = SyntheticReconciliationAlertSink(lambda *, deadline: scope_for(conn))
        with patch("postgres.reconciliation_delivery.run_command_transaction",
                   side_effect=ApiError(503, "commit_outcome_unknown")) as transaction:
            with self.assertRaisesRegex(ApiError, "commit_outcome_unknown"):
                sink.deliver(ENTRY, deadline=RequestDeadline(10, clock=lambda: 1))
        transaction.assert_called_once()
        self.assertEqual(conn.calls, [])


@unittest.skipUnless(ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database")
class PostgresReconciliationDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_delivery_" + uuid.uuid4().hex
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
        return (deadline, SyntheticReconciliationAlertOutbox(scope),
                SyntheticReconciliationAlertSink(scope), leases)

    def test_concurrent_consumers_confirm_and_ack_once(self):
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
            "SELECT count(*) FROM fuelops_correction_reconciliation_alert_delivery"
        ).fetchone()[0], 1)
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_correction_reconciliation_alert_receipt"
        ).fetchone()[0], 1)
        self.db.commit()
        self.assertTrue(all(conn.closed for conn in leases))

    def test_confirmation_before_receipt_replay_and_guards(self):
        deadline, outbox, sink, leases = self.boundaries()
        entry = outbox.pending(deadline=deadline)[0]

        class FailReceipt:
            def pending(self, *, deadline, limit):
                return outbox.pending(deadline=deadline, limit=limit)

            def acknowledge(self, entry, *, deadline):
                raise RuntimeError("synthetic receipt failure")

        with self.assertRaisesRegex(RuntimeError, "synthetic receipt failure"):
            SyntheticReconciliationAlertConsumer(FailReceipt(), sink).run_once(deadline=deadline)
        self.assertEqual(outbox.pending(deadline=deadline), [entry])
        self.assertEqual(SyntheticReconciliationAlertConsumer(outbox, sink).run_once(
            deadline=deadline), {
                "event": "correction_reconciliation_alert_delivery_batch",
                "observed": 1, "new_confirmations": 0, "new_receipts": 1,
            })
        self.assertEqual(SyntheticReconciliationAlertConsumer(outbox, sink).run_once(
            deadline=deadline)["observed"], 0)
        with self.assertRaisesRegex(ValueError, "unknown reconciliation outbox entry"):
            sink.deliver({**entry, "count": 3}, deadline=deadline)
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_correction_reconciliation_alert_delivery"
        ).fetchone()[0], 1)
        self.db.commit()
        table = "fuelops_correction_reconciliation_alert_delivery"
        for statement in ("UPDATE " + table + " SET outcome = outcome", "DELETE FROM " + table):
            with self.assertRaisesRegex(psycopg.Error, "append-only"):
                with self.db.transaction():
                    self.db.execute(statement)
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):
            with self.db.transaction():
                self.db.execute(
                    """INSERT INTO fuelops_correction_reconciliation_alert_delivery
                       (outcome, window_seconds, window_start)
                       VALUES ('non_fresh', 60, transaction_timestamp())"""
                )
        self.assertTrue(all(conn.closed for conn in leases))


if __name__ == "__main__":
    unittest.main()
