"""Synthetic inventory registration, lease and retention contracts."""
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

from postgres.certificate_inventory import SyntheticCertificateMonitorInventory
from postgres.migrate import apply_migrations
from postgres.request_deadline import RequestDeadline

DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)


class CertificateInventoryContractTests(unittest.TestCase):
    def test_invalid_configuration_fails_before_connection_lease(self):
        opened = []

        @contextmanager
        def scope(**_kwargs):
            opened.append(True)
            raise AssertionError("invalid input acquired a connection")
            yield

        inventory = SyntheticCertificateMonitorInventory(scope)
        deadline = RequestDeadline(10)
        invalid_calls = (
            lambda: inventory.register("bad monitor id", "server_tls", deadline=deadline),
            lambda: inventory.register("synthetic-a", "unknown", deadline=deadline),
            lambda: inventory.register("synthetic-a", "server_tls",
                                       interval_seconds=True, deadline=deadline),
            lambda: inventory.register("synthetic-a", "server_tls",
                                       retention_days=366, deadline=deadline),
            lambda: inventory.claim_due(deadline=deadline, limit=0),
            lambda: inventory.claim_due(deadline=deadline, lease_seconds=601),
            lambda: inventory.list_inventory(deadline=deadline, limit=101),
            lambda: inventory.set_enabled("synthetic-a", 1, deadline=deadline),
            lambda: inventory.complete(
                "synthetic-a", "not-a-token", 1, succeeded=True, deadline=deadline,
            ),
        )
        for call in invalid_calls:
            with self.subTest(call=call), self.assertRaises(ValueError):
                call()
        self.assertEqual(opened, [])

    def test_constructor_bounds(self):
        with self.assertRaises(ValueError):
            SyntheticCertificateMonitorInventory(lambda **_kwargs: None, max_monitors=0)
        with self.assertRaises(ValueError):
            SyntheticCertificateMonitorInventory(None)


@unittest.skipUnless(
    ENABLED,
    "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database",
)
class PostgresCertificateInventoryTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_cert_inventory_" + uuid.uuid4().hex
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
        self.inventory = SyntheticCertificateMonitorInventory(scope)
        self.deadline = lambda: RequestDeadline(30)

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

    def register(self, monitor_id="synthetic-monitor-a", **kwargs):
        return self.inventory.register(
            monitor_id, "server_tls", deadline=self.deadline(), **kwargs,
        )

    def test_registration_is_idempotent_and_policy_conflicts_are_rejected(self):
        first = self.register(interval_seconds=60, retention_days=30)
        self.assertEqual(first["status"], "registered")
        self.assertEqual(first["retention_days"], 30)
        repeated = self.register(interval_seconds=60, retention_days=30)
        self.assertEqual(repeated["status"], "unchanged")
        self.assertEqual(repeated["config_revision"], first["config_revision"])
        with self.assertRaisesRegex(ValueError, "certificate_inventory_monitor_conflict"):
            self.register(interval_seconds=120, retention_days=30)
        events = self.db.execute(
            "SELECT action FROM fuelops_certificate_monitor_inventory_event ORDER BY id"
        ).fetchall()
        self.assertEqual(events, [("registered",)])

    def test_policy_update_persists_retention_and_advances_revision(self):
        first = self.register(interval_seconds=60, retention_days=30)
        updated = self.inventory.update_policy(
            "synthetic-monitor-a", "client_ca_bundle",
            interval_seconds=300, retention_days=180, deadline=self.deadline(),
        )
        self.assertEqual(updated["status"], "updated")
        self.assertEqual(updated["config_revision"], first["config_revision"] + 1)
        self.assertEqual(updated["inspection_kind"], "client_ca_bundle")
        self.assertEqual(updated["retention_days"], 180)
        self.assertEqual(
            self.db.execute(
                "SELECT action, retention_days "
                "FROM fuelops_certificate_monitor_inventory_event ORDER BY id"
            ).fetchall(),
            [("registered", 30), ("policy_updated", 180)],
        )

    def test_policy_cannot_change_during_active_lease(self):
        self.register()
        claimed = self.inventory.claim_due(deadline=self.deadline(), limit=1)[0]
        with self.assertRaisesRegex(ValueError, "certificate_inventory_monitor_leased"):
            self.inventory.update_policy(
                claimed["monitor_id"], "client_ca_bundle",
                interval_seconds=300, retention_days=90, deadline=self.deadline(),
            )

    def test_disable_revokes_lease_and_reenable_makes_monitor_due(self):
        self.register()
        claimed = self.inventory.claim_due(deadline=self.deadline(), limit=1)[0]
        disabled = self.inventory.set_enabled(
            claimed["monitor_id"], False, deadline=self.deadline(),
        )
        self.assertEqual(disabled["status"], "disabled")
        self.assertFalse(disabled["lease_active"])
        self.assertEqual(self.inventory.claim_due(deadline=self.deadline()), [])
        stale = self.inventory.complete(
            claimed["monitor_id"], claimed["lease_token"], claimed["generation"],
            succeeded=True, deadline=self.deadline(),
        )
        self.assertEqual(stale["status"], "lease_lost")
        enabled = self.inventory.set_enabled(
            claimed["monitor_id"], True, deadline=self.deadline(),
        )
        self.assertEqual(enabled["status"], "enabled")
        self.assertEqual(len(self.inventory.claim_due(deadline=self.deadline())), 1)

    def test_claim_complete_and_bounded_retry_schedule(self):
        self.register(interval_seconds=60, retention_days=90)
        claimed = self.inventory.claim_due(deadline=self.deadline(), limit=1)[0]
        self.assertEqual(claimed["inspection_kind"], "server_tls")
        self.assertEqual(claimed["retention_days"], 90)
        failed = self.inventory.complete(
            claimed["monitor_id"], claimed["lease_token"], claimed["generation"],
            succeeded=False, retry_after_seconds=45, deadline=self.deadline(),
        )
        self.assertEqual(failed["status"], "retry_scheduled")
        self.assertEqual(self.inventory.claim_due(deadline=self.deadline()), [])
        self.db.execute(
            "UPDATE fuelops_certificate_monitor_inventory "
            "SET next_due_at = clock_timestamp() - interval '1 second' "
            "WHERE monitor_id = %s",
            ("synthetic-monitor-a",),
        )
        self.db.commit()
        retry = self.inventory.claim_due(deadline=self.deadline(), limit=1)[0]
        self.assertEqual(retry["generation"], claimed["generation"] + 1)
        completed = self.inventory.complete(
            retry["monitor_id"], retry["lease_token"], retry["generation"],
            succeeded=True, deadline=self.deadline(),
        )
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(self.inventory.claim_due(deadline=self.deadline()), [])

    def test_expired_lease_is_reclaimed_and_old_token_is_rejected(self):
        self.register()
        first = self.inventory.claim_due(deadline=self.deadline(), limit=1)[0]
        self.db.execute(
            "UPDATE fuelops_certificate_monitor_inventory "
            "SET lease_expires_at = clock_timestamp() - interval '1 second' "
            "WHERE monitor_id = %s",
            (first["monitor_id"],),
        )
        self.db.commit()
        second = self.inventory.claim_due(deadline=self.deadline(), limit=1)[0]
        self.assertEqual(second["generation"], first["generation"] + 1)
        self.assertNotEqual(second["lease_token"], first["lease_token"])
        stale = self.inventory.complete(
            first["monitor_id"], first["lease_token"], first["generation"],
            succeeded=True, deadline=self.deadline(),
        )
        self.assertEqual(stale["status"], "lease_lost")
        accepted = self.inventory.complete(
            second["monitor_id"], second["lease_token"], second["generation"],
            succeeded=True, deadline=self.deadline(),
        )
        self.assertEqual(accepted["status"], "completed")

    def test_concurrent_workers_never_claim_the_same_monitor(self):
        self.register()
        barrier = threading.Barrier(2)

        def claim():
            barrier.wait(timeout=5)
            return self.inventory.claim_due(
                deadline=RequestDeadline(20), limit=1,
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = [
                future.result(timeout=20)
                for future in (executor.submit(claim), executor.submit(claim))
            ]
        self.assertEqual(sum(len(result) for result in results), 1)

    def test_list_is_bounded_and_can_include_disabled_tombstones(self):
        self.register()
        self.inventory.set_enabled(
            "synthetic-monitor-a", False, deadline=self.deadline(),
        )
        self.assertEqual(self.inventory.list_inventory(
            deadline=self.deadline(), include_disabled=False,
        ), [])
        rows = self.inventory.list_inventory(
            deadline=self.deadline(), include_disabled=True, limit=1,
        )
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["enabled"])
        self.assertNotIn("lease_token", rows[0])
        self.assertEqual(set(rows[0]), {
            "event", "status", "monitor_id", "inspection_kind",
            "interval_seconds", "retention_days", "enabled",
            "config_revision", "claim_generation", "next_due_at",
            "last_started_at", "last_finished_at", "lease_active",
            "registered_at", "updated_at", "disabled_at",
        })

    def test_active_inventory_limit_is_enforced_across_tombstones(self):
        bounded = SyntheticCertificateMonitorInventory(self.scope, max_monitors=1)
        bounded.register(
            "synthetic-first", "server_tls", deadline=self.deadline(),
        )
        with self.assertRaisesRegex(ValueError, "certificate_inventory_active_limit"):
            bounded.register(
                "synthetic-second", "server_tls", deadline=self.deadline(),
            )
        bounded.set_enabled(
            "synthetic-first", False, deadline=self.deadline(),
        )
        bounded.register(
            "synthetic-second", "client_ca_bundle", deadline=self.deadline(),
        )
        with self.assertRaisesRegex(ValueError, "certificate_inventory_active_limit"):
            bounded.set_enabled(
                "synthetic-first", True, deadline=self.deadline(),
            )
        rows = bounded.list_inventory(
            deadline=self.deadline(), include_disabled=True,
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(row["enabled"] for row in rows), 1)

    def test_inventory_and_audit_are_not_deletable_or_rewritable(self):
        self.register()
        with self.assertRaises(psycopg.Error):
            with self.db.transaction():
                self.db.execute(
                    "DELETE FROM fuelops_certificate_monitor_inventory "
                    "WHERE monitor_id = %s", ("synthetic-monitor-a",),
                )
        with self.assertRaises(psycopg.Error):
            with self.db.transaction():
                self.db.execute(
                    "UPDATE fuelops_certificate_monitor_inventory_event "
                    "SET action = action WHERE monitor_id = %s",
                    ("synthetic-monitor-a",),
                )


if __name__ == "__main__":
    unittest.main()
