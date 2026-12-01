"""Synthetic durable retry, lease, dead-letter and recovery contracts."""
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
from postgres.reconciliation_delivery import SyntheticReconciliationAlertConsumer
from postgres.reconciliation_outbox import SyntheticReconciliationAlertOutbox
from postgres.reconciliation_retry import (
    SyntheticReconciliationAlertRetryQueue,
)
from postgres.request_deadline import RequestDeadline
from stock_api import ApiError

DSN = os.environ.get("FUELOPS_POSTGRES_DSN")


@unittest.skipUnless(DSN and psycopg,
                     "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database")
class PostgresReconciliationRetryTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_retry_" + uuid.uuid4().hex
        self.admin = psycopg.connect(DSN, autocommit=True)
        self.admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.db = self.connect()
        apply_migrations(self.db, expected_schema=self.schema)

        @contextmanager
        def scope(*, deadline):
            connection = self.connect()
            try:
                yield connection
            finally:
                connection.close()

        self.scope = scope
        self.outbox = SyntheticReconciliationAlertOutbox(scope)
        self.queue = SyntheticReconciliationAlertRetryQueue(
            scope, max_attempts=2, lease_seconds=5,
            base_delay_seconds=1, max_delay_seconds=4,
        )
        self.entry = self.seed_entry()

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
        self.admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)))
        self.admin.close()

    def seed_entry(self):
        self.db.execute(
            """INSERT INTO fuelops_correction_reconciliation_audit
               (request_id, outcome) VALUES (%s, 'conflict')""",
            (uuid.uuid4().hex,),
        )
        self.db.commit()
        claims = SyntheticReconciliationAlertClaims(
            self.scope, threshold=1, window_seconds=60,
        )
        self.assertEqual(len(claims.claim(deadline=RequestDeadline(10))), 1)
        pending = self.outbox.pending(deadline=RequestDeadline(10), limit=5)
        self.assertEqual(len(pending), 1)
        return pending[0]

    def test_retry_backoff_dead_letter_authorized_requeue_and_receipt(self):
        deadline = RequestDeadline(20)
        first = self.queue.claim_due(deadline=deadline, limit=1)
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["attempt"], 1)
        self.assertEqual(first[0]["entry"], self.entry)

        scheduled = self.queue.record_failure(
            self.entry, lease_token=first[0]["lease_token"],
            generation=first[0]["generation"], attempt=first[0]["attempt"],
            failure_code="alert_transport_unavailable", deadline=deadline,
        )
        self.assertEqual(scheduled, {
            "status": "retry_scheduled", "attempt": 1, "delay_seconds": 1.0,
        })
        self.assertEqual(self.queue.claim_due(deadline=deadline), [])

        self.db.execute(
            """UPDATE fuelops_correction_reconciliation_alert_retry_state
                  SET next_attempt_at = clock_timestamp() - interval '1 second'
                WHERE outcome = %s AND window_seconds = %s AND window_start = %s""",
            (self.entry["outcome"], self.entry["window_seconds"],
             self.entry["window_start"]),
        )
        self.db.commit()
        second = self.queue.claim_due(deadline=deadline, limit=1)
        self.assertEqual(second[0]["attempt"], 2)
        dead = self.queue.record_failure(
            self.entry, lease_token=second[0]["lease_token"],
            generation=second[0]["generation"], attempt=second[0]["attempt"],
            failure_code="alert_transport_unavailable", deadline=deadline,
        )
        self.assertEqual(dead["status"], "dead_lettered")

        letters = self.queue.dead_letters(deadline=deadline)
        self.assertEqual(len(letters), 1)
        self.assertEqual(letters[0]["entry"], self.entry)
        self.assertEqual(letters[0]["attempt_count"], 2)
        self.assertEqual(letters[0]["failure_code"], "alert_transport_unavailable")
        self.assertNotIn("reviewer", repr(letters[0]))

        denied = SyntheticReconciliationAlertRetryQueue(
            self.scope, max_attempts=2, authorize_requeue=lambda *_args: False,
        )
        with self.assertRaisesRegex(PermissionError, "forbidden"):
            denied.requeue_dead_letter(
                self.entry, generation=1, reason_code="operator_reviewed",
                reviewer={"role": "synthetic-reviewer"}, deadline=deadline,
            )
        self.assertEqual(len(self.queue.dead_letters(deadline=deadline)), 1)

        boolean_authorized = SyntheticReconciliationAlertRetryQueue(
            self.scope, max_attempts=2,
            authorize_requeue=lambda *_args: True,
        )
        with self.assertRaisesRegex(PermissionError, "forbidden"):
            boolean_authorized.requeue_dead_letter(
                self.entry, generation=1, reason_code="operator_reviewed",
                reviewer={"role": "synthetic-reviewer"}, deadline=deadline,
            )

        invalid_identity = SyntheticReconciliationAlertRetryQueue(
            self.scope, max_attempts=2,
            authorize_requeue=lambda *_args: {
                "tenant": "synthetic-ops", "actor": "bad actor",
            },
        )
        with self.assertRaisesRegex(PermissionError, "forbidden"):
            invalid_identity.requeue_dead_letter(
                self.entry, generation=1, reason_code="operator_reviewed",
                reviewer={"role": "synthetic-reviewer"}, deadline=deadline,
            )

        authorized = SyntheticReconciliationAlertRetryQueue(
            self.scope, max_attempts=2,
            authorize_requeue=lambda reviewer, _entry, _reason: (
                {"tenant": "synthetic-ops", "actor": "reviewer-01"}
                if reviewer == {"role": "synthetic-reviewer"} else None
            ),
        )
        self.assertTrue(authorized.requeue_dead_letter(
            self.entry, generation=1, reason_code="provider_configuration_fixed",
            reviewer={"role": "synthetic-reviewer"}, deadline=deadline,
        ))
        audit = self.db.execute(
            """SELECT reason_code, reviewer_tenant, reviewer_actor
                 FROM fuelops_correction_reconciliation_alert_requeue"""
        ).fetchone()
        self.assertEqual(audit, (
            "provider_configuration_fixed", "synthetic-ops", "reviewer-01",
        ))
        with self.assertRaises(psycopg.Error):
            self.db.execute(
                """INSERT INTO fuelops_correction_reconciliation_alert_requeue
                   (outcome, window_seconds, window_start, generation, reason_code)
                   VALUES (%s, %s, %s, 99, 'operator_reviewed')""",
                (self.entry["outcome"], self.entry["window_seconds"],
                 self.entry["window_start"]),
            )
        self.db.rollback()
        self.assertEqual(authorized.dead_letters(deadline=deadline), [])

        replay = authorized.claim_due(deadline=deadline, limit=1)
        self.assertEqual(len(replay), 1)
        self.assertEqual(replay[0]["generation"], 2)
        self.assertEqual(replay[0]["attempt"], 1)
        self.assertTrue(self.outbox.acknowledge(
            self.entry, deadline=deadline,
            lease_token=replay[0]["lease_token"],
            generation=replay[0]["generation"],
        ))
        self.assertEqual(authorized.claim_due(deadline=deadline), [])
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_correction_reconciliation_alert_dead_letter"
        ).fetchone()[0], 1)
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_correction_reconciliation_alert_requeue"
        ).fetchone()[0], 1)
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_correction_reconciliation_alert_receipt"
        ).fetchone()[0], 1)

    def test_unknown_failure_is_dead_lettered_without_retry(self):
        claimed = self.queue.claim_due(deadline=RequestDeadline(10), limit=1)[0]
        result = self.queue.record_failure(
            self.entry, lease_token=claimed["lease_token"],
            generation=claimed["generation"], attempt=claimed["attempt"],
            failure_code="unclassified_failure", deadline=RequestDeadline(10),
        )
        self.assertEqual(result["status"], "dead_lettered")
        self.assertEqual(self.queue.claim_due(deadline=RequestDeadline(10)), [])
        self.assertEqual(
            self.queue.dead_letters(deadline=RequestDeadline(10))[0]["failure_code"],
            "unclassified_failure",
        )

    def test_provider_rate_limit_is_dead_lettered_without_early_retry(self):
        claimed = self.queue.claim_due(deadline=RequestDeadline(10), limit=1)[0]
        result = self.queue.record_failure(
            self.entry, lease_token=claimed["lease_token"],
            generation=claimed["generation"], attempt=claimed["attempt"],
            failure_code="alert_rate_limited", deadline=RequestDeadline(10),
        )
        self.assertEqual(result["status"], "dead_lettered")
        letters = self.queue.dead_letters(deadline=RequestDeadline(10))
        self.assertEqual(letters[0]["failure_code"], "alert_rate_limited")
        self.assertEqual(self.queue.claim_due(deadline=RequestDeadline(10)), [])

    def test_consumer_dead_letters_oversized_provider_retry_after(self):
        class RateLimited:
            def deliver(self, _entry, *, deadline):
                raise ApiError(503, "alert_rate_limited")

        consumer = SyntheticReconciliationAlertConsumer(
            self.outbox, RateLimited(), self.queue,
        )
        with self.assertRaisesRegex(ApiError, "alert_rate_limited"):
            consumer.run_once(deadline=RequestDeadline(10), limit=1)
        letters = self.queue.dead_letters(deadline=RequestDeadline(10))
        self.assertEqual(letters[0]["failure_code"], "alert_rate_limited")
        self.assertEqual(self.queue.claim_due(deadline=RequestDeadline(10)), [])

    def test_expired_final_worker_lease_becomes_dead_letter(self):
        one_attempt = SyntheticReconciliationAlertRetryQueue(
            self.scope, max_attempts=1, lease_seconds=5,
        )
        claimed = one_attempt.claim_due(deadline=RequestDeadline(10), limit=1)[0]
        self.db.execute(
            """UPDATE fuelops_correction_reconciliation_alert_retry_state
                  SET lease_expires_at = clock_timestamp() - interval '1 second'
                WHERE outcome = %s AND window_seconds = %s AND window_start = %s""",
            (self.entry["outcome"], self.entry["window_seconds"],
             self.entry["window_start"]),
        )
        self.db.commit()
        self.assertEqual(one_attempt.claim_due(deadline=RequestDeadline(10)), [])
        letters = one_attempt.dead_letters(deadline=RequestDeadline(10))
        self.assertEqual(len(letters), 1)
        self.assertEqual(letters[0]["failure_code"], "worker_lease_expired")
        self.assertEqual(letters[0]["attempt_count"], 1)

    def test_postgres_consumer_uses_durable_retry_schedule(self):
        class Unavailable:
            def deliver(self, _entry, *, deadline):
                raise ApiError(503, "alert_transport_unavailable")

        consumer = SyntheticReconciliationAlertConsumer(self.outbox, Unavailable(), self.queue)
        with self.assertRaisesRegex(ApiError, "alert_transport_unavailable"):
            consumer.run_once(deadline=RequestDeadline(10), limit=1)
        self.assertEqual(
            SyntheticReconciliationAlertRetryQueue(self.scope).claim_due(
                deadline=RequestDeadline(10), limit=1,
            ),
            [],
        )
        row = self.db.execute(
            """SELECT attempt_count, last_failure_code, lease_token
                 FROM fuelops_correction_reconciliation_alert_retry_state
                WHERE outcome = %s AND window_seconds = %s AND window_start = %s""",
            (self.entry["outcome"], self.entry["window_seconds"],
             self.entry["window_start"]),
        ).fetchone()
        self.assertEqual(row[0], 1)
        self.assertEqual(row[1], "alert_transport_unavailable")
        self.assertIsNone(row[2])


if __name__ == "__main__":
    unittest.main()
