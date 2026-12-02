"""Synthetic lifecycle and orchestration contracts for certificate-health cycles."""
import threading
import unittest

from postgres.certificate_health_cycle import CertificateHealthCycle


class FakeDeadline:
    def __init__(self, *, expired=False):
        self.expired = expired
        self.calls = 0

    def remaining(self):
        self.calls += 1
        if self.expired:
            raise RuntimeError("synthetic deadline detail")
        return 5.0


def monitor_result(*, checked=True, state="warning", transition="alert",
                   persisted=True, inspection_failed=False, queued=True):
    value = {
        "checked": checked,
        "state": state,
        "transition": transition,
        "persisted": persisted,
        "inspection_failed": inspection_failed,
    }
    if persisted:
        value["queued"] = queued
    return value


class FakeMonitor:
    def __init__(self, result, order=None, name="monitor"):
        self.result = result
        self.order = order
        self.name = name
        self.calls = 0

    def run_once(self, *, deadline):
        deadline.remaining()
        self.calls += 1
        if self.order is not None:
            self.order.append(self.name)
        if isinstance(self.result, Exception):
            raise self.result
        return dict(self.result)


class FakeConsumer:
    def __init__(self, result=None, order=None, error=None):
        self.result = result or {
            "event": "fuelops_certificate_health_delivery_batch",
            "observed": 1,
            "new_confirmations": 1,
            "new_receipts": 1,
        }
        self.order = order
        self.error = error
        self.calls = 0
        self.limit = None

    def run_once(self, *, deadline, limit):
        deadline.remaining()
        self.calls += 1
        self.limit = limit
        if self.order is not None:
            self.order.append("delivery")
        if self.error is not None:
            raise self.error
        return dict(self.result)


class CertificateHealthCycleTests(unittest.TestCase):
    def test_inspects_all_monitors_before_one_delivery_batch(self):
        order = []
        first = FakeMonitor(monitor_result(), order, "first")
        second = FakeMonitor(
            monitor_result(
                state="healthy", transition="unchanged", queued=False,
            ),
            order, "second",
        )
        consumer = FakeConsumer(order=order)
        cycle = CertificateHealthCycle([first, second], consumer)

        result = cycle.run_once(deadline=FakeDeadline(), delivery_limit=7)

        self.assertEqual(order, ["first", "second", "delivery"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["checked"], 2)
        self.assertEqual(result["queued_transitions"], 1)
        self.assertEqual(result["delivery_observed"], 1)
        self.assertEqual(consumer.limit, 7)

    def test_not_due_is_counted_as_skip_and_does_not_fail_cycle(self):
        monitor = FakeMonitor(monitor_result(
            checked=False, state="unknown", transition="not_due",
            persisted=False, inspection_failed=False,
        ))
        consumer = FakeConsumer()
        result = CertificateHealthCycle([monitor], consumer).run_once(
            deadline=FakeDeadline(),
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["checked"], 0)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(consumer.calls, 1)

    def test_inspection_failure_is_persisted_and_reported_as_partial(self):
        monitor = FakeMonitor(monitor_result(
            state="unhealthy", transition="alert", inspection_failed=True,
        ))
        result = CertificateHealthCycle([monitor], FakeConsumer()).run_once(
            deadline=FakeDeadline(),
        )
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["inspection_failures"], 1)
        self.assertEqual(result["queued_transitions"], 1)

    def test_persistence_failure_is_partial_but_existing_events_are_drained(self):
        monitor = FakeMonitor(monitor_result(
            checked=True, state="unknown", transition="persistence_failed",
            persisted=False, inspection_failed=False,
        ))
        consumer = FakeConsumer()
        result = CertificateHealthCycle([monitor], consumer).run_once(
            deadline=FakeDeadline(),
        )
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["persistence_failures"], 1)
        self.assertEqual(consumer.calls, 1)

    def test_monitor_exception_fails_closed_without_exposing_detail(self):
        monitor = FakeMonitor(RuntimeError("synthetic secret detail"))
        consumer = FakeConsumer()
        result = CertificateHealthCycle([monitor], consumer).run_once(
            deadline=FakeDeadline(),
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure_stage"], "inspection")
        self.assertEqual(consumer.calls, 0)
        self.assertNotIn("synthetic secret detail", repr(result))

    def test_malformed_monitor_result_stops_before_delivery(self):
        monitor = FakeMonitor({"status": "expired", "subject": "synthetic"})
        consumer = FakeConsumer()
        result = CertificateHealthCycle([monitor], consumer).run_once(
            deadline=FakeDeadline(),
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure_stage"], "inspection")
        self.assertEqual(consumer.calls, 0)

    def test_delivery_exception_is_generic_and_does_not_leak_provider_detail(self):
        consumer = FakeConsumer(error=RuntimeError("synthetic provider response"))
        result = CertificateHealthCycle([], consumer).run_once(
            deadline=FakeDeadline(),
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure_stage"], "delivery")
        self.assertNotIn("synthetic provider response", repr(result))

    def test_malformed_delivery_counts_fail_closed(self):
        consumer = FakeConsumer(result={
            "event": "fuelops_certificate_health_delivery_batch",
            "observed": 101,
            "new_confirmations": 0,
            "new_receipts": 0,
        })
        result = CertificateHealthCycle([], consumer).run_once(
            deadline=FakeDeadline(), delivery_limit=10,
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure_stage"], "delivery")

    def test_expired_deadline_prevents_all_dependency_calls(self):
        monitor = FakeMonitor(monitor_result())
        consumer = FakeConsumer()
        result = CertificateHealthCycle([monitor], consumer).run_once(
            deadline=FakeDeadline(expired=True),
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure_stage"], "inspection")
        self.assertEqual(monitor.calls, 0)
        self.assertEqual(consumer.calls, 0)

    def test_close_prevents_new_cycles_and_is_idempotent(self):
        monitor = FakeMonitor(monitor_result())
        consumer = FakeConsumer()
        cycle = CertificateHealthCycle([monitor], consumer)
        self.assertEqual(cycle.close(), {"closed": True, "running": False})
        self.assertEqual(cycle.close(), {"closed": True, "running": False})
        result = cycle.run_once(deadline=FakeDeadline())
        self.assertEqual(result["status"], "closed")
        self.assertEqual(monitor.calls, 0)
        self.assertEqual(consumer.calls, 0)

    def test_close_during_inflight_cycle_allows_current_call_to_finish(self):
        started = threading.Event()
        release = threading.Event()
        outcomes = []

        class BlockingMonitor:
            def run_once(self, *, deadline):
                deadline.remaining()
                started.set()
                release.wait(2)
                return monitor_result(state="healthy", transition="unchanged",
                                      queued=False)

        consumer = FakeConsumer()
        cycle = CertificateHealthCycle([BlockingMonitor()], consumer)
        worker = threading.Thread(
            target=lambda: outcomes.append(cycle.run_once(deadline=FakeDeadline())),
        )
        worker.start()
        self.assertTrue(started.wait(1))
        self.assertEqual(cycle.close(), {"closed": True, "running": True})
        release.set()
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(outcomes[0]["status"], "completed")
        self.assertEqual(cycle.run_once(deadline=FakeDeadline())["status"], "closed")

    def test_overlapping_cycle_is_rejected(self):
        started = threading.Event()
        release = threading.Event()

        class BlockingMonitor:
            def run_once(self, *, deadline):
                deadline.remaining()
                started.set()
                release.wait(2)
                return monitor_result(state="healthy", transition="unchanged",
                                      queued=False)

        cycle = CertificateHealthCycle([BlockingMonitor()], FakeConsumer())
        worker = threading.Thread(target=lambda: cycle.run_once(deadline=FakeDeadline()))
        worker.start()
        self.assertTrue(started.wait(1))
        result = cycle.run_once(deadline=FakeDeadline())
        self.assertEqual(result["status"], "already_running")
        release.set()
        worker.join(3)
        self.assertFalse(worker.is_alive())

    def test_bounds_and_dependency_validation(self):
        with self.assertRaisesRegex(ValueError, "certificate_health_cycle_monitors_invalid"):
            CertificateHealthCycle([FakeMonitor(monitor_result()) for _ in range(129)],
                                   FakeConsumer())
        repeated = FakeMonitor(monitor_result())
        with self.assertRaisesRegex(ValueError, "certificate_health_cycle_monitor_duplicate"):
            CertificateHealthCycle([repeated, repeated], FakeConsumer())
        with self.assertRaisesRegex(ValueError, "certificate_health_cycle_consumer_invalid"):
            CertificateHealthCycle([], object())
        cycle = CertificateHealthCycle([], FakeConsumer())
        with self.assertRaisesRegex(ValueError, "certificate_health_cycle_delivery_limit_invalid"):
            cycle.run_once(deadline=FakeDeadline(), delivery_limit=101)
        with self.assertRaisesRegex(ValueError, "certificate_health_cycle_deadline_required"):
            cycle.run_once(deadline=object())

    def test_status_snapshot_contains_only_aggregate_lifecycle_data(self):
        cycle = CertificateHealthCycle(
            [FakeMonitor(monitor_result())], FakeConsumer(),
        )
        cycle.run_once(deadline=FakeDeadline())
        snapshot = cycle.status_snapshot()
        self.assertEqual(snapshot["runs"], 1)
        self.assertEqual(snapshot["last_status"], "completed")
        self.assertEqual(snapshot["monitor_count"], 1)
        self.assertNotIn("synthetic", repr(snapshot))


if __name__ == "__main__":
    unittest.main()
