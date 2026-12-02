"""Synthetic durable certificate-health transition/outbox contracts."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
import threading
import unittest
import uuid

try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None

from postgres.certificate_monitor import DurableCertificateHealthMonitor
from postgres.certificate_transition_outbox import (
    SyntheticCertificateHealthTransitionOutbox,
    entry_key,
    transition_idempotency_key,
)
from postgres.migrate import apply_migrations
from postgres.request_deadline import RequestDeadline

DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)


class FakeClock:
    def __init__(self, value=100.0):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class CertificateTransitionOutboxContractTests(unittest.TestCase):
    def test_idempotency_key_and_entry_are_exact_and_stable(self):
        key = transition_idempotency_key(
            "synthetic-client", 1, "alert", "warning",
        )
        entry = {
            "event": "fuelops_certificate_health_transition_v1",
            "monitor": "synthetic-client",
            "sequence": 1,
            "transition": "alert",
            "state": "warning",
            "idempotency_key": key,
        }
        self.assertEqual(entry_key(entry), ("synthetic-client", 1, key))
        self.assertEqual(
            key,
            transition_idempotency_key(
                "synthetic-client", 1, "alert", "warning",
            ),
        )
        for invalid in (
            {**entry, "idempotency_key": "fuelops-cert-health-v1-" + "0" * 64},
            {**entry, "extra": "synthetic-secret"},
            {**entry, "sequence": True},
            {**entry, "state": "certificate_subject"},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                entry_key(invalid)

    def test_invalid_inputs_fail_before_connection_lease(self):
        opened = []

        def scope(**kwargs):
            opened.append(kwargs)
            raise AssertionError("invalid input acquired a connection")

        outbox = SyntheticCertificateHealthTransitionOutbox(scope)
        deadline = RequestDeadline(10)
        for monitor_id, state in (
            ("bad monitor id", "healthy"),
            ("synthetic-client", "private_status"),
            ("synthetic-client", None),
        ):
            with self.subTest(monitor_id=monitor_id, state=state):
                with self.assertRaises(ValueError):
                    outbox.observe_state(monitor_id, state, deadline=deadline)
        for limit in (0, 101, True, 1.5):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                outbox.pending(deadline=deadline, limit=limit)
        with self.assertRaises(ValueError):
            outbox.acknowledge({}, deadline=deadline)
        self.assertEqual(opened, [])

    def test_durable_monitor_handles_restart_recovery_and_sanitizes_results(self):
        clock = FakeClock()
        state = {"status": "expired"}
        observations = []

        class FakeOutbox:
            current = None

            def observe_state(self, monitor_id, normalized, *, deadline):
                deadline.remaining()
                previous = self.current
                if previous == normalized:
                    transition, queued = "unchanged", False
                elif normalized == "healthy" and previous is not None:
                    transition, queued = "recovered", True
                elif normalized == "healthy":
                    transition, queued = "unchanged", False
                else:
                    transition, queued = "alert", True
                self.current = normalized
                observations.append((monitor_id, normalized, transition))
                return {
                    "event": "fuelops_certificate_health_transition_v1",
                    "monitor": monitor_id,
                    "state": normalized,
                    "transition": transition,
                    "sequence": len(observations),
                    "queued": queued,
                    "idempotency_key": (
                        "fuelops-cert-health-v1-" + "a" * 64 if queued else None
                    ),
                }

        outbox = FakeOutbox()
        first = DurableCertificateHealthMonitor(
            "synthetic-client", lambda: dict(state), outbox,
            interval_seconds=30, clock=clock,
        )
        deadline = RequestDeadline(10)
        initial = first.run_once(deadline=deadline)
        self.assertEqual(initial["transition"], "alert")
        self.assertTrue(initial["persisted"])

        # A new monitor instance has no local prior state. The durable store
        # still knows the previous state was unhealthy and emits recovery.
        state["status"] = "valid"
        clock.advance(30)
        restarted = DurableCertificateHealthMonitor(
            "synthetic-client", lambda: dict(state), outbox,
            interval_seconds=30, clock=clock,
        )
        recovered = restarted.run_once(deadline=deadline)
        self.assertEqual(recovered["transition"], "recovered")
        self.assertTrue(recovered["queued"])
        self.assertNotIn("synthetic-client", repr(restarted.status_snapshot()))
        self.assertEqual(
            [item[2] for item in observations], ["alert", "recovered"],
        )


@unittest.skipUnless(
    ENABLED,
    "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database",
)
class PostgresCertificateTransitionOutboxTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_cert_health_" + uuid.uuid4().hex
        self.admin = psycopg.connect(DSN, autocommit=True)
        self.admin.execute(
            sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema))
        )
        self.db = self.connect()
        apply_migrations(self.db, expected_schema=self.schema)
        self.deadline = RequestDeadline(20)
        self.outbox = SyntheticCertificateHealthTransitionOutbox(self.scope)

    def connect(self):
        connection = psycopg.connect(DSN)
        try:
            connection.execute(
                sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema))
            )
            connection.commit()
            return connection
        except BaseException:
            connection.close()
            raise

    @contextmanager
    def scope(self, *, deadline):
        deadline.remaining()
        connection = self.connect()
        try:
            yield connection
        finally:
            connection.close()

    def tearDown(self):
        self.db.close()
        self.admin.execute(
            sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema))
        )
        self.admin.close()

    def test_restart_recovery_stable_sequence_and_idempotent_receipts(self):
        initial = self.outbox.observe_state(
            "synthetic-client-a", "healthy", deadline=self.deadline,
        )
        self.assertEqual(initial["transition"], "unchanged")
        self.assertFalse(initial["queued"])
        self.assertEqual(self.outbox.pending(deadline=self.deadline), [])

        warning = self.outbox.observe_state(
            "synthetic-client-a", "warning", deadline=self.deadline,
        )
        self.assertEqual(warning["sequence"], 1)
        self.assertEqual(warning["transition"], "alert")
        self.assertTrue(warning["queued"])
        repeated = self.outbox.observe_state(
            "synthetic-client-a", "warning", deadline=self.deadline,
        )
        self.assertEqual(repeated["transition"], "unchanged")
        self.assertEqual(repeated["sequence"], 1)

        pending = self.outbox.pending(deadline=self.deadline)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["idempotency_key"], warning["idempotency_key"])
        self.assertEqual(set(pending[0]), {
            "event", "monitor", "sequence", "transition", "state", "idempotency_key",
        })
        self.assertTrue(self.outbox.acknowledge(pending[0], deadline=self.deadline))
        self.assertFalse(self.outbox.acknowledge(pending[0], deadline=self.deadline))

        unhealthy = self.outbox.observe_state(
            "synthetic-client-a", "unhealthy", deadline=self.deadline,
        )
        self.assertEqual(unhealthy["sequence"], 2)
        self.assertTrue(self.outbox.acknowledge(
            self.outbox.pending(deadline=self.deadline)[0],
            deadline=self.deadline,
        ))

        # The new process has no in-memory prior state. The database still
        # emits a recovery transition and advances the durable sequence.
        clock = FakeClock()
        monitor = DurableCertificateHealthMonitor(
            "synthetic-client-a",
            lambda: {"status": "valid"},
            self.outbox,
            interval_seconds=30,
            clock=clock,
        )
        recovered = monitor.run_once(deadline=RequestDeadline(20))
        self.assertTrue(recovered["persisted"])
        self.assertEqual(recovered["transition"], "recovered")
        self.assertEqual(recovered["state"], "healthy")
        self.assertTrue(recovered["queued"])
        pending = self.outbox.pending(deadline=self.deadline)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["sequence"], 3)
        self.assertEqual(pending[0]["transition"], "recovered")
        self.assertTrue(self.outbox.acknowledge(pending[0], deadline=self.deadline))
        self.assertEqual(self.outbox.pending(deadline=self.deadline), [])

    def test_concurrent_observations_create_one_transition(self):
        barrier = threading.Barrier(2)

        def observe():
            barrier.wait(timeout=5)
            return self.outbox.observe_state(
                "synthetic-race-client", "unhealthy",
                deadline=RequestDeadline(20),
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = [future.result(timeout=20) for future in (
                executor.submit(observe), executor.submit(observe),
            )]
        self.assertEqual(sum(result["queued"] for result in results), 1)
        self.assertEqual(
            [result["transition"] for result in results].count("alert"), 1,
        )
        self.assertEqual(len(self.outbox.pending(deadline=self.deadline)), 1)

    def test_unknown_receipt_and_append_only_guards(self):
        unknown_key = transition_idempotency_key(
            "synthetic-unknown", 1, "alert", "warning",
        )
        unknown = {
            "event": "fuelops_certificate_health_transition_v1",
            "monitor": "synthetic-unknown",
            "sequence": 1,
            "transition": "alert",
            "state": "warning",
            "idempotency_key": unknown_key,
        }
        with self.assertRaisesRegex(ValueError, "unknown_certificate_health_transition"):
            self.outbox.acknowledge(unknown, deadline=self.deadline)

        self.outbox.observe_state(
            "synthetic-immutable-client", "warning", deadline=self.deadline,
        )
        with self.assertRaisesRegex(psycopg.Error, "append-only"):
            with self.db.transaction():
                self.db.execute(
                    "UPDATE fuelops_certificate_health_transition_outbox "
                    "SET state = state WHERE monitor_id = %s",
                    ("synthetic-immutable-client",),
                )
        with self.assertRaises(psycopg.Error):
            with self.db.transaction():
                self.db.execute(
                    "DELETE FROM fuelops_certificate_health_monitor_state "
                    "WHERE monitor_id = %s",
                    ("synthetic-immutable-client",),
                )
        event = self.outbox.pending(deadline=self.deadline)[0]
        self.outbox.acknowledge(event, deadline=self.deadline)
        with self.assertRaisesRegex(psycopg.Error, "append-only"):
            with self.db.transaction():
                self.db.execute(
                    "UPDATE fuelops_certificate_health_transition_receipt "
                    "SET acknowledged_at = acknowledged_at "
                    "WHERE monitor_id = %s AND sequence = %s",
                    (event["monitor"], event["sequence"]),
                )


if __name__ == "__main__":
    unittest.main()
