"""Synthetic contract tests for fixed-schema Prometheus exposition."""
import unittest

from postgres.metrics_exposition import render_prometheus_metrics


def pool_snapshot():
    return {
        "max_size": 4,
        "total": 3,
        "idle": 1,
        "leased": 1,
        "creating": 1,
        "waiting": 2,
        "closed": False,
        "counters": {
            "acquisitions": 5,
            "created": 2,
            "reused": 3,
            "waits": 7,
            "acquire_timeouts": 1,
            "connect_failures": 2,
            "discarded": 1,
            "closed_idle": 0,
        },
    }


def reconciliation_snapshot():
    return {
        "threshold": 3,
        "window_seconds": 60,
        "window_active": True,
        "counts": {
            "conflict": 2,
            "non_fresh": 0,
            "not_observed": 1,
            "unavailable": 0,
        },
    }


class PrometheusExpositionTests(unittest.TestCase):
    def test_renders_deterministic_fixed_names_and_only_fixed_outcome_labels(self):
        rendered = render_prometheus_metrics(
            pool_snapshot(), reconciliation_snapshot(),
        )
        self.assertEqual(rendered, render_prometheus_metrics(
            pool_snapshot(), reconciliation_snapshot(),
        ))
        self.assertTrue(rendered.endswith("\n"))
        self.assertIn(
            "# TYPE fuelops_postgres_pool_acquisitions_total counter", rendered,
        )
        self.assertIn("fuelops_postgres_pool_waiting_connections 2", rendered)
        self.assertIn(
            'fuelops_reconciliation_alert_window_observations{outcome="conflict"} 2',
            rendered,
        )
        self.assertIn(
            'fuelops_reconciliation_alert_window_observations{outcome="not_observed"} 1',
            rendered,
        )
        self.assertNotIn("tenant", rendered)
        self.assertNotIn("station", rendered)
        self.assertNotIn("secret", rendered)
        self.assertNotIn("request_id", rendered)

    def test_rejects_unknown_pool_and_monitor_fields(self):
        pool = pool_snapshot()
        pool["dsn"] = "synthetic-secret"
        with self.assertRaisesRegex(ValueError, "invalid_pool_metrics_snapshot"):
            render_prometheus_metrics(pool, reconciliation_snapshot())
        monitor = reconciliation_snapshot()
        monitor["actor"] = "synthetic-actor"
        with self.assertRaisesRegex(ValueError, "invalid_reconciliation_metrics_snapshot"):
            render_prometheus_metrics(pool_snapshot(), monitor)

    def test_rejects_boolean_or_negative_pool_counters(self):
        for value in (True, -1, 1.5, "2"):
            with self.subTest(value=value):
                pool = pool_snapshot()
                pool["counters"]["waits"] = value
                with self.assertRaisesRegex(ValueError, "invalid_pool_metrics_snapshot"):
                    render_prometheus_metrics(pool, reconciliation_snapshot())

    def test_rejects_inconsistent_pool_gauges_and_counters(self):
        pool = pool_snapshot()
        pool["total"] = 4
        with self.assertRaisesRegex(ValueError, "invalid_pool_metrics_snapshot"):
            render_prometheus_metrics(pool, reconciliation_snapshot())
        pool = pool_snapshot()
        pool["counters"]["acquisitions"] += 1
        with self.assertRaisesRegex(ValueError, "invalid_pool_metrics_snapshot"):
            render_prometheus_metrics(pool, reconciliation_snapshot())

    def test_rejects_invalid_window_and_unbounded_outcome_counts(self):
        for seconds in (True, 0, -1, 3601, float("inf"), "60"):
            with self.subTest(seconds=seconds):
                monitor = reconciliation_snapshot()
                monitor["window_seconds"] = seconds
                with self.assertRaisesRegex(ValueError, "invalid_reconciliation_metrics_snapshot"):
                    render_prometheus_metrics(pool_snapshot(), monitor)
        monitor = reconciliation_snapshot()
        monitor["counts"]["conflict"] = monitor["threshold"] + 1
        with self.assertRaisesRegex(ValueError, "invalid_reconciliation_metrics_snapshot"):
            render_prometheus_metrics(pool_snapshot(), monitor)

    def test_rejects_unstarted_window_with_observations_and_label_injection(self):
        monitor = reconciliation_snapshot()
        monitor["window_active"] = False
        with self.assertRaisesRegex(ValueError, "invalid_reconciliation_metrics_snapshot"):
            render_prometheus_metrics(pool_snapshot(), monitor)
        monitor = reconciliation_snapshot()
        monitor["counts"]["unexpected{tenant=secret}"] = 1
        with self.assertRaisesRegex(ValueError, "invalid_reconciliation_metrics_snapshot"):
            render_prometheus_metrics(pool_snapshot(), monitor)


if __name__ == "__main__":
    unittest.main()
