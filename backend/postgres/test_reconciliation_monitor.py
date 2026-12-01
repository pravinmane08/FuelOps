"""Synthetic bounded reconciliation alert policy and gateway integration."""
from contextlib import contextmanager
import json
import threading
import unittest
from unittest.mock import patch

from postgres.reconciliation_monitor import ReconciliationMonitor
from postgres.correction_gateway import application
from postgres.correction_api import PostgresCorrectionStore
from postgres.test_correction_gateway import (
    AUDIENCE, COMMAND, ISSUER, TOKEN, GatewayRequests, verify,
)
from stock_api import ApiError


class ReconciliationMonitorTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.now = 100.0
        self.monitor = ReconciliationMonitor(
            self.events.append, threshold=2, window_seconds=10,
            clock=lambda: self.now,
        )

    def test_threshold_window_and_fixed_schema(self):
        self.monitor("matched")
        self.monitor("unknown-secret-outcome")
        self.monitor(None)
        self.monitor("conflict")
        self.monitor("unavailable")
        self.assertEqual(self.events, [])
        self.monitor("conflict")
        self.monitor("conflict")
        self.assertEqual(self.events, [{
            "event": "correction_reconciliation_alert",
            "outcome": "conflict", "count": 2, "window_seconds": 10,
        }])
        self.monitor("unavailable")
        self.assertEqual([e["outcome"] for e in self.events],
                         ["conflict", "unavailable"])
        self.now = 109.999
        self.monitor("conflict")
        self.assertEqual(len(self.events), 2)
        self.now = 110.0
        self.monitor("conflict")
        self.monitor("conflict")
        self.assertEqual([e["outcome"] for e in self.events],
                         ["conflict", "unavailable", "conflict"])
        self.assertEqual(set(self.events[-1]),
                         {"event", "outcome", "count", "window_seconds"})

    def test_concurrent_observations_emit_once_and_state_is_bounded(self):
        barrier = threading.Barrier(12)
        def observe():
            barrier.wait()
            self.monitor("non_fresh")
        threads = [threading.Thread(target=observe) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual([e["outcome"] for e in self.events], ["non_fresh"])
        self.assertEqual(self.monitor._counts["non_fresh"], 2)
        self.assertEqual(len(self.monitor._counts), 4)

    def test_invalid_clock_regression_and_sink_failure_fail_closed(self):
        values = iter((100.0, 99.0, float("nan"), 101.0))
        events = []
        monitor = ReconciliationMonitor(
            events.append, threshold=2, window_seconds=10,
            clock=lambda: next(values),
        )
        for _ in range(5):
            monitor("not_observed")
        self.assertEqual([e["outcome"] for e in events], ["not_observed"])

        def failing_sink(event):
            raise RuntimeError("synthetic sink secret")
        failing = ReconciliationMonitor(failing_sink, threshold=1, clock=lambda: 1)
        failing("conflict")
        failing("conflict")

    def test_configuration_bounds(self):
        for threshold in (True, 0, 1001, 1.5, "2"):
            with self.subTest(threshold=threshold), self.assertRaises(ValueError):
                ReconciliationMonitor(self.events.append, threshold=threshold)
        for window in (True, 0, -1, 3601, float("inf"), "10"):
            with self.subTest(window=window), self.assertRaises(ValueError):
                ReconciliationMonitor(self.events.append, window_seconds=window)
        with self.assertRaises(ValueError):
            ReconciliationMonitor(None)
        with self.assertRaises(ValueError):
            ReconciliationMonitor(self.events.append, clock=None)


    def test_metrics_snapshot_is_fixed_schema_and_returns_a_defensive_copy(self):
        before = self.monitor.metrics_snapshot()
        self.assertEqual(set(before), {
            "threshold", "window_seconds", "window_active", "counts",
        })
        self.assertEqual(before["threshold"], 2)
        self.assertEqual(before["window_seconds"], 10)
        self.assertFalse(before["window_active"])
        self.assertEqual(set(before["counts"]), {
            "conflict", "non_fresh", "not_observed", "unavailable",
        })
        self.assertEqual(set(before["counts"].values()), {0})

        self.monitor("conflict")
        snapshot = self.monitor.metrics_snapshot()
        self.assertTrue(snapshot["window_active"])
        self.assertEqual(snapshot["counts"]["conflict"], 1)
        snapshot["counts"]["conflict"] = 999
        self.assertEqual(self.monitor.metrics_snapshot()["counts"]["conflict"], 1)
        self.assertNotIn("tenant", snapshot)
        self.assertNotIn("station", snapshot)


class GatewayMonitorTests(GatewayRequests, unittest.TestCase):
    def test_opt_in_alerts_are_bounded_and_do_not_change_responses(self):
        events = []
        leases = []
        @contextmanager
        def scope(*, deadline=None):
            connection = object()
            leases.append(connection)
            yield connection

        monitor = ReconciliationMonitor(events.append, threshold=2,
                                        clock=lambda: 100)
        app = application(
            scope, verify, ISSUER, AUDIENCE, events.append,
            identity_clock=lambda: 1000, telemetry_clock=lambda: 10,
            reconcile_unknown=True, reconciliation_monitor=monitor,
        )
        with patch.object(PostgresCorrectionStore, "correct",
                          side_effect=ApiError(503, "commit_outcome_unknown")) as command, \
                patch.object(PostgresCorrectionStore, "outcome",
                             side_effect=ApiError(404, "correction_outcome_not_found")) as outcome:
            for _ in range(3):
                response, body = self.request(
                    app, "POST", COMMAND, token=TOKEN, payload=self.payload(), key="fix-secret",
                )
                self.assertEqual((response[0], body),
                                 ("503 Service Unavailable", {"error": "commit_outcome_unknown"}))
        self.assertEqual((command.call_count, outcome.call_count, len(leases)), (3, 3, 6))
        alerts = [e for e in events if e["event"] == "correction_reconciliation_alert"]
        self.assertEqual(alerts, [{
            "event": "correction_reconciliation_alert",
            "outcome": "not_observed", "count": 2, "window_seconds": 60,
        }])
        self.assertNotIn("secret", json.dumps(alerts))
        self.assertEqual([e["event"] for e in events].count("http_request"), 3)

    def test_monitor_is_optional_and_failure_is_best_effort(self):
        events = []
        @contextmanager
        def scope(*, deadline=None):
            yield object()
        with self.assertRaises(ValueError):
            application(scope, verify, ISSUER, AUDIENCE, events.append,
                        reconciliation_monitor="invalid")
        def failing_monitor(outcome):
            raise RuntimeError("synthetic monitor secret")
        app = application(
            scope, verify, ISSUER, AUDIENCE, events.append,
            identity_clock=lambda: 1000, reconcile_unknown=True,
            reconciliation_monitor=failing_monitor,
        )
        with patch.object(PostgresCorrectionStore, "correct",
                          side_effect=ApiError(503, "commit_outcome_unknown")), \
                patch.object(PostgresCorrectionStore, "outcome",
                             side_effect=ApiError(404, "correction_outcome_not_found")):
            response, body = self.request(
                app, "POST", COMMAND, payload=self.payload(), key="fix-secret",
            )
        self.assertEqual((response[0], body),
                         ("503 Service Unavailable", {"error": "commit_outcome_unknown"}))
        self.assertNotIn("secret", json.dumps(events))


if __name__ == "__main__":
    unittest.main()
