"""Synthetic inventory-backed certificate-health cycle contracts."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import os
import threading
import unittest
import uuid

try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None

from postgres.certificate_health_cycle import InventoryCertificateHealthCycle
from postgres.certificate_inventory import SyntheticCertificateMonitorInventory
from postgres.migrate import apply_migrations
from postgres.request_deadline import RequestDeadline


DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)


class FakeDeadline:
    def remaining(self):
        return 5.0


def claim(monitor_id="synthetic-monitor-a", inspection_kind="server_tls"):
    now = datetime.now(timezone.utc)
    return {
        "event": "fuelops_certificate_monitor_inventory_v1",
        "monitor_id": monitor_id,
        "inspection_kind": inspection_kind,
        "interval_seconds": 300,
        "retention_days": 90,
        "config_revision": 1,
        "generation": 1,
        "lease_token": str(uuid.uuid4()),
        "lease_expires_at": now + timedelta(seconds=60),
        "next_due_at": now,
    }


def observation(*, transition="alert", state="warning", persisted=True,
                inspection_failed=False, queued=True):
    value = {
        "checked": True,
        "state": state,
        "transition": transition,
        "persisted": persisted,
        "inspection_failed": inspection_failed,
    }
    if persisted:
        value["queued"] = queued
    return value


class FakeInventory:
    def __init__(self, claims=None, completion_status=None):
        self.claims = list(claims or [])
        self.completion_status = completion_status
        self.completions = []
        self.claim_calls = 0

    def claim_due(self, *, deadline, limit, lease_seconds):
        deadline.remaining()
        self.claim_calls += 1
        self.claim_arguments = (limit, lease_seconds)
        return list(self.claims)

    def complete(self, monitor_id, lease_token, generation, *, succeeded,
                 deadline, retry_after_seconds=None):
        deadline.remaining()
        self.completions.append({
            "monitor_id": monitor_id,
            "lease_token": lease_token,
            "generation": generation,
            "succeeded": succeeded,
            "retry_after_seconds": retry_after_seconds,
        })
        status = self.completion_status or (
            "completed" if succeeded else "retry_scheduled"
        )
        result = {
            "event": "fuelops_certificate_monitor_inventory_v1",
            "status": status,
            "monitor_id": monitor_id,
            "generation": generation,
        }
        if status != "lease_lost":
            result.update({
                "next_due_at": datetime.now(timezone.utc) + timedelta(seconds=30),
                "retention_days": 90,
            })
        return result


class FakeMonitor:
    def __init__(self, result=None, error=None):
        self.result = result or observation(transition="unchanged",
                                            state="healthy", queued=False)
        self.error = error
        self.calls = 0

    def run_once(self, *, deadline):
        deadline.remaining()
        self.calls += 1
        if self.error:
            raise self.error
        return dict(self.result)


class FakeConsumer:
    def __init__(self):
        self.calls = 0
        self.result = {
            "event": "fuelops_certificate_health_delivery_batch",
            "observed": 0,
            "new_confirmations": 0,
            "new_receipts": 0,
        }

    def run_once(self, *, deadline, limit):
        deadline.remaining()
        self.calls += 1
        self.limit = limit
        return dict(self.result)


class InventoryCertificateHealthCycleTests(unittest.TestCase):
    def test_claim_is_mapped_without_exposing_lease_token_to_factory(self):
        leased = claim(inspection_kind="client_ca_bundle")
        inventory = FakeInventory([leased])
        monitor = FakeMonitor()
        consumer = FakeConsumer()
        factory_calls = []

        def factory(**kwargs):
            factory_calls.append(kwargs)
            return monitor

        cycle = InventoryCertificateHealthCycle(
            inventory, factory, consumer, max_batch=5,
            lease_seconds=45, retry_after_seconds=30,
        )
        result = cycle.run_once(
            deadline=FakeDeadline(), inventory_limit=2, delivery_limit=7,
        )

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["claimed"], 1)
        self.assertEqual(result["checked"], 1)
        self.assertEqual(result["completed"], 1)
        self.assertEqual(factory_calls, [{
            "monitor_id": leased["monitor_id"],
            "inspection_kind": "client_ca_bundle",
            "interval_seconds": 300,
        }])
        self.assertNotIn("lease_token", repr(factory_calls))
        self.assertEqual(inventory.completions[0]["lease_token"], leased["lease_token"])
        self.assertTrue(inventory.completions[0]["succeeded"])
        self.assertIsNone(inventory.completions[0]["retry_after_seconds"])
        self.assertEqual(consumer.calls, 1)
        self.assertEqual(consumer.limit, 7)

    def test_persistence_failure_schedules_bounded_inventory_retry(self):
        inventory = FakeInventory([claim()])
        monitor = FakeMonitor(observation(
            transition="persistence_failed", state="unknown", persisted=False,
        ))
        consumer = FakeConsumer()
        cycle = InventoryCertificateHealthCycle(
            inventory, lambda **_kwargs: monitor, consumer,
            retry_after_seconds=75,
        )

        result = cycle.run_once(deadline=FakeDeadline())

        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["persistence_failures"], 1)
        self.assertEqual(result["retry_scheduled"], 1)
        self.assertFalse(inventory.completions[0]["succeeded"])
        self.assertEqual(inventory.completions[0]["retry_after_seconds"], 75)
        self.assertEqual(consumer.calls, 1)

    def test_inspector_failure_persisted_as_unhealthy_completes_inventory_lease(self):
        inventory = FakeInventory([claim()])
        monitor = FakeMonitor(observation(
            transition="alert", state="unhealthy",
            inspection_failed=True, queued=True,
        ))
        cycle = InventoryCertificateHealthCycle(
            inventory, lambda **_kwargs: monitor, FakeConsumer(),
        )

        result = cycle.run_once(deadline=FakeDeadline())

        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["inspection_failures"], 1)
        self.assertEqual(result["completed"], 1)
        self.assertTrue(inventory.completions[0]["succeeded"])

    def test_factory_failure_is_sanitized_and_retried(self):
        inventory = FakeInventory([claim()])
        consumer = FakeConsumer()

        def factory(**_kwargs):
            raise RuntimeError("synthetic secret path and provider detail")

        result = InventoryCertificateHealthCycle(
            inventory, factory, consumer,
        ).run_once(deadline=FakeDeadline())

        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["monitor_failures"], 1)
        self.assertEqual(result["retry_scheduled"], 1)
        self.assertNotIn("synthetic secret path", repr(result))
        self.assertEqual(consumer.calls, 1)

    def test_malformed_claim_fails_closed_before_factory_or_delivery(self):
        bad = claim()
        bad["certificate_pem"] = "synthetic material"
        inventory = FakeInventory([bad])
        factory_calls = []
        consumer = FakeConsumer()

        result = InventoryCertificateHealthCycle(
            inventory, lambda **kwargs: factory_calls.append(kwargs), consumer,
        ).run_once(deadline=FakeDeadline())

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure_stage"], "inventory_claim")
        self.assertEqual(factory_calls, [])
        self.assertEqual(consumer.calls, 0)
        self.assertNotIn("synthetic material", repr(result))

    def test_lost_lease_is_reported_without_claiming_completion(self):
        inventory = FakeInventory([claim()], completion_status="lease_lost")
        cycle = InventoryCertificateHealthCycle(
            inventory, lambda **_kwargs: FakeMonitor(), FakeConsumer(),
        )

        result = cycle.run_once(deadline=FakeDeadline())

        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["lease_lost"], 1)
        self.assertEqual(result["completed"], 0)

    def test_close_rejects_future_cycles(self):
        inventory = FakeInventory()
        cycle = InventoryCertificateHealthCycle(
            inventory, lambda **_kwargs: FakeMonitor(), FakeConsumer(),
        )
        self.assertEqual(cycle.close(), {"closed": True, "running": False})
        self.assertEqual(cycle.run_once(deadline=FakeDeadline())["status"], "closed")
        self.assertEqual(inventory.claim_calls, 0)

    def test_overlapping_cycles_are_rejected(self):
        started = threading.Event()
        release = threading.Event()
        inventory = FakeInventory([claim()])

        class BlockingMonitor:
            def run_once(self, *, deadline):
                started.set()
                release.wait(2)
                return observation(transition="unchanged", state="healthy",
                                   queued=False)

        cycle = InventoryCertificateHealthCycle(
            inventory, lambda **_kwargs: BlockingMonitor(), FakeConsumer(),
        )
        outcomes = []
        worker = threading.Thread(
            target=lambda: outcomes.append(cycle.run_once(deadline=FakeDeadline())),
        )
        worker.start()
        self.assertTrue(started.wait(1))
        overlapping = cycle.run_once(deadline=FakeDeadline())
        self.assertEqual(overlapping["status"], "already_running")
        release.set()
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(outcomes[0]["status"], "completed")


@unittest.skipUnless(
    ENABLED,
    "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database",
)
class PostgresInventoryCertificateHealthCycleTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_cert_cycle_" + uuid.uuid4().hex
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

        self.inventory = SyntheticCertificateMonitorInventory(scope)
        self.deadline = lambda: RequestDeadline(30)

    def connect(self):
        connection = psycopg.connect(DSN)
        connection.execute(
            sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema))
        )
        connection.commit()
        return connection

    def tearDown(self):
        self.db.close()
        self.admin.execute(
            sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema))
        )
        self.admin.close()

    def test_cycle_claims_inspects_and_completes_due_inventory_rows(self):
        self.inventory.register(
            "synthetic-cycle-monitor", "server_tls",
            interval_seconds=60, retention_days=30, deadline=self.deadline(),
        )
        factory_calls = []

        def factory(**kwargs):
            factory_calls.append(kwargs)
            return FakeMonitor(observation(
                transition="unchanged", state="healthy", queued=False,
            ))

        cycle = InventoryCertificateHealthCycle(
            self.inventory, factory, FakeConsumer(), max_batch=10,
        )
        result = cycle.run_once(deadline=self.deadline(), inventory_limit=5)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["claimed"], 1)
        self.assertEqual(result["completed"], 1)
        self.assertEqual(factory_calls[0]["monitor_id"], "synthetic-cycle-monitor")
        rows = self.inventory.list_inventory(
            deadline=self.deadline(), include_disabled=False,
        )
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["lease_active"])
        self.assertIsNotNone(rows[0]["last_finished_at"])
        self.assertEqual(self.inventory.claim_due(
            deadline=self.deadline(), limit=5,
        ), [])

    def test_failed_persistence_schedules_database_retry_and_releases_lease(self):
        self.inventory.register(
            "synthetic-retry-monitor", "client_certificate",
            interval_seconds=60, retention_days=30, deadline=self.deadline(),
        )

        def factory(**_kwargs):
            return FakeMonitor(observation(
                transition="persistence_failed", state="unknown",
                persisted=False, queued=False,
            ))

        cycle = InventoryCertificateHealthCycle(
            self.inventory, factory, FakeConsumer(), retry_after_seconds=45,
        )
        result = cycle.run_once(deadline=self.deadline())

        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["retry_scheduled"], 1)
        rows = self.inventory.list_inventory(
            deadline=self.deadline(), include_disabled=False,
        )
        self.assertFalse(rows[0]["lease_active"])
        self.assertEqual(self.inventory.claim_due(
            deadline=self.deadline(), limit=5,
        ), [])


if __name__ == "__main__":
    unittest.main()
