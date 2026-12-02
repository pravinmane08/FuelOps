"""Synthetic contracts for the bounded certificate-health monitor."""
import threading
import unittest

from postgres.certificate_monitor import CertificateHealthMonitor


class FakeClock:
    def __init__(self, value=100.0):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class CertificateHealthMonitorTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.events = []

    def emit(self, event):
        self.events.append(dict(event))
        return "accepted"

    def monitor(self, inspect, emit=None, **options):
        return CertificateHealthMonitor(
            "synthetic-metrics-client",
            inspect,
            emit or self.emit,
            clock=self.clock,
            interval_seconds=30,
            **options,
        )

    def test_initial_healthy_state_does_not_emit(self):
        monitor = self.monitor(lambda: {"status": "good"})
        result = monitor.run_once()
        self.assertEqual(result["state"], "healthy")
        self.assertEqual(result["transition"], "unchanged")
        self.assertEqual(self.events, [])

    def test_warning_is_emitted_once_until_state_changes(self):
        monitor = self.monitor(lambda: {"status": "ocsp_expiring_soon"})
        first = monitor.run_once()
        self.assertEqual(first["transition"], "alert")
        self.assertEqual(self.events[0]["state"], "warning")
        self.clock.advance(30)
        second = monitor.run_once()
        self.assertEqual(second["transition"], "unchanged")
        self.assertEqual(len(self.events), 1)

    def test_recovery_emits_one_recovery_transition(self):
        state = {"status": "expired"}
        monitor = self.monitor(lambda: dict(state))
        self.assertEqual(monitor.run_once()["state"], "unhealthy")
        state["status"] = "valid"
        self.clock.advance(30)
        result = monitor.run_once()
        self.assertEqual(result["transition"], "recovered")
        self.assertEqual(self.events[-1]["state"], "healthy")
        self.assertEqual(self.events[-1]["transition"], "recovered")

    def test_unknown_status_fails_closed_without_echoing_raw_value(self):
        monitor = self.monitor(lambda: {"status": "synthetic_private_detail"})
        result = monitor.run_once()
        self.assertEqual(result["state"], "unhealthy")
        self.assertEqual(self.events[0]["state"], "unhealthy")
        self.assertNotIn("synthetic_private_detail", repr(self.events[0]))

    def test_inspector_exception_becomes_generic_unhealthy_state(self):
        def fail():
            raise RuntimeError("synthetic private diagnostic")

        monitor = self.monitor(fail)
        result = monitor.run_once()
        self.assertTrue(result["inspection_failed"])
        self.assertEqual(result["state"], "unhealthy")
        self.assertNotIn("synthetic private diagnostic", repr(self.events))

    def test_not_due_skips_inspection(self):
        calls = []
        monitor = self.monitor(lambda: calls.append(1) or {"status": "healthy"})
        monitor.run_once()
        result = monitor.run_once()
        self.assertEqual(result["transition"], "not_due")
        self.assertEqual(len(calls), 1)

    def test_unconfirmed_sink_retries_same_idempotency_key(self):
        attempts = []

        def sink(event):
            attempts.append(dict(event))
            return "unconfirmed" if len(attempts) == 1 else "accepted"

        monitor = self.monitor(
            lambda: {"status": "revoked"},
            emit=sink,
        )
        first = monitor.run_once()
        self.assertEqual(first["transition"], "delivery_failed")
        self.assertEqual(first["state"], "unknown")
        self.clock.advance(30)
        second = monitor.run_once()
        self.assertEqual(second["transition"], "alert")
        self.assertEqual(
            attempts[0]["idempotency_key"],
            attempts[1]["idempotency_key"],
        )
        self.assertEqual(monitor.status_snapshot()["confirmed_transitions"], 1)

    def test_sink_exception_does_not_advance_state(self):
        def sink(_event):
            raise RuntimeError("synthetic transport detail")

        monitor = self.monitor(lambda: {"status": "expired"}, emit=sink)
        result = monitor.run_once()
        self.assertEqual(result["transition"], "delivery_failed")
        self.assertEqual(monitor.status_snapshot()["state"], "unknown")

    def test_concurrent_run_is_rejected_without_second_inspection(self):
        started = threading.Event()
        release = threading.Event()
        calls = []

        def inspect():
            calls.append(1)
            started.set()
            release.wait(2)
            return {"status": "healthy"}

        monitor = self.monitor(inspect)
        worker = threading.Thread(target=monitor.run_once)
        worker.start()
        self.assertTrue(started.wait(1))
        concurrent = monitor.run_once()
        self.assertEqual(concurrent["transition"], "already_running")
        release.set()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(calls), 1)

    def test_monotonic_clock_rollback_fails_closed(self):
        monitor = self.monitor(lambda: {"status": "healthy"})
        monitor.run_once()
        self.clock.value = 99
        result = monitor.run_once()
        self.assertEqual(result["transition"], "clock_invalid")

    def test_status_snapshot_excludes_monitor_identity(self):
        monitor = self.monitor(lambda: {"status": "healthy"})
        monitor.run_once()
        snapshot = monitor.status_snapshot()
        self.assertEqual(
            set(snapshot),
            {
                "state", "checks", "confirmed_transitions", "running",
                "next_check_in_seconds",
            },
        )
        self.assertNotIn("synthetic-metrics-client", repr(snapshot))

    def test_configuration_is_bounded(self):
        with self.assertRaisesRegex(ValueError, "certificate_monitor_id_invalid"):
            CertificateHealthMonitor(
                "contains a space", lambda: {"status": "healthy"}, self.emit,
            )
        with self.assertRaisesRegex(ValueError, "certificate_monitor_interval_invalid"):
            CertificateHealthMonitor(
                "synthetic-client", lambda: {"status": "healthy"}, self.emit,
                interval_seconds=1,
            )
        with self.assertRaisesRegex(ValueError, "certificate_monitor_callbacks_required"):
            CertificateHealthMonitor(
                "synthetic-client", None, self.emit,
            )


if __name__ == "__main__":
    unittest.main()
