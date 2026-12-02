"""Synthetic leased delivery, retry, dead-letter and recovery contracts."""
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

from postgres.certificate_transition_delivery import (
    SyntheticCertificateHealthRetryQueue,
    SyntheticCertificateHealthTransitionConsumer,
)
from postgres.certificate_transition_outbox import (
    SyntheticCertificateHealthTransitionOutbox,
)
from postgres.migrate import apply_migrations
from postgres.request_deadline import RequestDeadline

DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)


class CertificateHealthDeliveryContractTests(unittest.TestCase):
    def test_configuration_and_limits_fail_before_connection_lease(self):
        opened = []

        def scope(**_kwargs):
            opened.append(True)
            raise AssertionError("invalid configuration acquired a connection")

        with self.assertRaises(ValueError):
            SyntheticCertificateHealthRetryQueue(scope, max_attempts=0)
        with self.assertRaises(ValueError):
            SyntheticCertificateHealthRetryQueue(scope, lease_seconds=4)
        with self.assertRaises(ValueError):
            SyntheticCertificateHealthRetryQueue(
                scope, base_delay_seconds=10, max_delay_seconds=5,
            )
        queue = SyntheticCertificateHealthRetryQueue(scope)
        with self.assertRaises(ValueError):
            queue.claim_due(deadline=RequestDeadline(5), limit=0)
        with self.assertRaises(ValueError):
            queue.dead_letters(deadline=RequestDeadline(5), limit=101)
        self.assertEqual(opened, [])

    def test_dependencies_are_explicit(self):
        with self.assertRaises(ValueError):
            SyntheticCertificateHealthTransitionConsumer(None, None, None)


@unittest.skipUnless(
    ENABLED,
    "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database",
)
class PostgresCertificateHealthDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_cert_delivery_" + uuid.uuid4().hex
        self.admin = psycopg.connect(DSN, autocommit=True)
        self.admin.execute(
            sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema))
        )
        self.db = self.connect()
        apply_migrations(self.db, expected_schema=self.schema)

        @contextmanager
        def scope(*, deadline):
            deadline.remaining()
            connection = self.connect()
            try:
                yield connection
            finally:
                connection.close()

        self.scope = scope
        self.outbox = SyntheticCertificateHealthTransitionOutbox(scope)
        self.queue = SyntheticCertificateHealthRetryQueue(
            scope, max_attempts=2, lease_seconds=5,
            base_delay_seconds=1, max_delay_seconds=4,
        )
        self.deadline = RequestDeadline(30)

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

    def tearDown(self):
        self.db.close()
        self.admin.execute(
            sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema))
        )
        self.admin.close()

    def seed(self, monitor="synthetic-delivery-client"):
        result = self.outbox.observe_state(
            monitor, "warning", deadline=self.deadline,
        )
        self.assertTrue(result["queued"])
        return self.outbox.pending(deadline=self.deadline)[0]

    def test_claim_and_lease_aware_acknowledgement_are_atomic(self):
        entry = self.seed()
        claimed = self.queue.claim_due(deadline=self.deadline, limit=1)
        self.assertEqual(len(claimed), 1)
        item = claimed[0]
        self.assertEqual(item["entry"], entry)
        self.assertEqual(item["attempt"], 1)
        with self.assertRaisesRegex(ValueError, "certificate_health_lease_required"):
            self.outbox.acknowledge(entry, deadline=self.deadline)
        self.assertTrue(self.outbox.acknowledge(
            entry, deadline=self.deadline,
            lease_token=item["lease_token"], generation=item["generation"],
        ))
        self.assertEqual(self.outbox.pending(deadline=self.deadline), [])
        self.assertEqual(self.queue.claim_due(deadline=self.deadline), [])
        self.assertFalse(self.outbox.acknowledge(
            entry, deadline=self.deadline,
            lease_token=item["lease_token"], generation=item["generation"],
        ))

    def test_transient_backoff_dead_letter_and_authorized_requeue(self):
        entry = self.seed()
        first = self.queue.claim_due(deadline=self.deadline, limit=1)[0]
        scheduled = self.queue.record_failure(
            entry, lease_token=first["lease_token"],
            generation=first["generation"], attempt=first["attempt"],
            failure_code="certificate_delivery_unavailable",
            deadline=self.deadline,
        )
        self.assertEqual(scheduled["status"], "retry_scheduled")
        self.assertEqual(scheduled["delay_seconds"], 1.0)
        self.db.execute(
            """UPDATE fuelops_certificate_health_transition_retry_state
                  SET next_attempt_at = clock_timestamp() - interval '1 second'
                WHERE monitor_id = %s AND sequence = %s""",
            (entry["monitor"], entry["sequence"]),
        )
        self.db.commit()
        second = self.queue.claim_due(deadline=self.deadline, limit=1)[0]
        self.assertEqual(second["attempt"], 2)
        dead = self.queue.record_failure(
            entry, lease_token=second["lease_token"],
            generation=second["generation"], attempt=second["attempt"],
            failure_code="certificate_delivery_unavailable",
            deadline=self.deadline,
        )
        self.assertEqual(dead["status"], "dead_lettered")
        letters = self.queue.dead_letters(deadline=self.deadline)
        self.assertEqual(len(letters), 1)
        self.assertEqual(letters[0]["entry"], entry)
        self.assertEqual(letters[0]["failure_code"], "certificate_delivery_unavailable")
        self.assertEqual(self.queue.claim_due(deadline=self.deadline), [])

        def authorize(reviewer, _entry, _reason):
            if reviewer == {"role": "synthetic-reviewer"}:
                return {"tenant": "synthetic-ops", "actor": "reviewer-01"}
            return None

        authorized = SyntheticCertificateHealthRetryQueue(
            self.scope, max_attempts=2, lease_seconds=5,
            base_delay_seconds=1, max_delay_seconds=4,
            authorize_requeue=authorize,
        )
        self.assertTrue(authorized.requeue_dead_letter(
            entry, generation=1, reason_code="operator_reviewed",
            reviewer={"role": "synthetic-reviewer"}, deadline=self.deadline,
        ))
        audit = self.db.execute(
            """SELECT reason_code, reviewer_tenant, reviewer_actor
                 FROM fuelops_certificate_health_transition_requeue"""
        ).fetchone()
        self.assertEqual(audit, (
            "operator_reviewed", "synthetic-ops", "reviewer-01",
        ))
        replay = authorized.claim_due(deadline=self.deadline, limit=1)[0]
        self.assertEqual(replay["generation"], 2)
        self.assertEqual(replay["attempt"], 1)
        self.assertTrue(self.outbox.acknowledge(
            entry, deadline=self.deadline,
            lease_token=replay["lease_token"], generation=replay["generation"],
        ))
        self.assertEqual(authorized.dead_letters(deadline=self.deadline), [])
        self.assertEqual(authorized.claim_due(deadline=self.deadline), [])

    def test_unknown_failure_is_dead_lettered_immediately(self):
        entry = self.seed("synthetic-unknown-failure")
        claimed = self.queue.claim_due(deadline=self.deadline, limit=1)[0]
        result = self.queue.record_failure(
            entry, lease_token=claimed["lease_token"],
            generation=claimed["generation"], attempt=claimed["attempt"],
            failure_code="unclassified_failure", deadline=self.deadline,
        )
        self.assertEqual(result["status"], "dead_lettered")
        self.assertEqual(
            self.queue.dead_letters(deadline=self.deadline)[0]["failure_code"],
            "unclassified_failure",
        )
        with self.assertRaisesRegex(ValueError, "certificate_health_lease_required"):
            self.outbox.acknowledge(entry, deadline=self.deadline)
        self.assertEqual(self.queue.claim_due(deadline=self.deadline), [])

    def test_expired_final_worker_lease_is_dead_lettered(self):
        entry = self.seed("synthetic-expired-lease")
        one_attempt = SyntheticCertificateHealthRetryQueue(
            self.scope, max_attempts=1, lease_seconds=5,
        )
        claimed = one_attempt.claim_due(deadline=self.deadline, limit=1)[0]
        self.db.execute(
            """UPDATE fuelops_certificate_health_transition_retry_state
                  SET lease_expires_at = clock_timestamp() - interval '1 second'
                WHERE monitor_id = %s AND sequence = %s""",
            (entry["monitor"], entry["sequence"]),
        )
        self.db.commit()
        self.assertEqual(one_attempt.claim_due(deadline=self.deadline), [])
        letters = one_attempt.dead_letters(deadline=self.deadline)
        self.assertEqual(len(letters), 1)
        self.assertEqual(letters[0]["failure_code"], "worker_lease_expired")
        self.assertEqual(letters[0]["attempt_count"], 1)

    def test_concurrent_workers_do_not_claim_the_same_transition(self):
        entry = self.seed("synthetic-racing-workers")
        barrier = threading.Barrier(2)

        def claim():
            barrier.wait(timeout=5)
            return self.queue.claim_due(deadline=RequestDeadline(20), limit=1)

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = [
                future.result(timeout=20)
                for future in (executor.submit(claim), executor.submit(claim))
            ]
        self.assertEqual(sum(len(result) for result in results), 1)
        claimed = next(item[0] for item in results if item)
        self.assertEqual(claimed["entry"], entry)

    def test_consumer_confirms_before_receipt_and_records_retryable_failure(self):
        entry = self.seed("synthetic-consumer-success")

        class Sink:
            def deliver(self, value, *, deadline):
                deadline.remaining()
                self.assert_entry = value
                return True

        consumer = SyntheticCertificateHealthTransitionConsumer(
            self.outbox, self.queue, Sink(),
        )
        result = consumer.run_once(deadline=self.deadline, limit=1)
        self.assertEqual(result["observed"], 1)
        self.assertEqual(result["new_confirmations"], 1)
        self.assertEqual(self.outbox.pending(deadline=self.deadline), [])

        failed_entry = self.seed("synthetic-consumer-failure")

        class Unavailable(Exception):
            code = "certificate_delivery_unavailable"

        class FailingSink:
            def deliver(self, _value, *, deadline):
                deadline.remaining()
                raise Unavailable("synthetic transport failure")

        one_attempt = SyntheticCertificateHealthRetryQueue(
            self.scope, max_attempts=1, lease_seconds=5,
        )
        failing = SyntheticCertificateHealthTransitionConsumer(
            self.outbox, one_attempt, FailingSink(),
        )
        with self.assertRaises(Unavailable):
            failing.run_once(deadline=self.deadline, limit=1)
        letters = one_attempt.dead_letters(deadline=self.deadline)
        self.assertEqual(len(letters), 1)
        self.assertEqual(letters[0]["entry"], failed_entry)


if __name__ == "__main__":
    unittest.main()
