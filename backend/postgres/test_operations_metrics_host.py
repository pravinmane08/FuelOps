"""Synthetic lifecycle contracts for the operations metrics host."""
from contextlib import contextmanager
from io import BytesIO
import json
import threading
import unittest
from unittest.mock import patch

from identity_adapter import TokenVerificationError
from postgres.metrics_gateway import PATH
from postgres.operations_metrics_host import OperationsMetricsHost


ISSUER = "https://issuer.synthetic.invalid"
AUDIENCE = "fuelops-synthetic"


def pool_snapshot():
    return {
        "max_size": 4,
        "total": 1,
        "idle": 1,
        "leased": 0,
        "creating": 0,
        "waiting": 0,
        "closed": False,
        "counters": {
            "acquisitions": 1,
            "created": 1,
            "reused": 0,
            "waits": 0,
            "acquire_timeouts": 0,
            "connect_failures": 0,
            "discarded": 0,
            "closed_idle": 0,
        },
    }


def reconciliation_snapshot():
    return {
        "threshold": 3,
        "window_seconds": 60,
        "window_active": False,
        "counts": {
            "conflict": 0,
            "non_fresh": 0,
            "not_observed": 0,
            "unavailable": 0,
        },
    }


class FakeConnection:
    @contextmanager
    def transaction(self):
        yield self


class FakePool:
    def __init__(self, name, events):
        self.name = name
        self.events = events
        self.connection = FakeConnection()
        self.leases = 0
        self.close_calls = 0

    def metrics_snapshot(self):
        return pool_snapshot()

    @contextmanager
    def lease(self):
        self.leases += 1
        yield self.connection

    def close(self):
        self.close_calls += 1
        self.events.append(self.name + ".close")


class FakeMonitor:
    def metrics_snapshot(self):
        return reconciliation_snapshot()


class FakePublisher:
    def __init__(self, observed_pool, metrics_pool, *, interval_seconds,
                 stale_after_seconds):
        self.events = observed_pool.events
        self.state = "new"
        self.close_results = [True]
        self.start_calls = 0
        self.close_calls = 0

    def start(self):
        self.start_calls += 1
        self.state = "running"
        self.events.append("publisher.start")
        return self

    def close(self, *, timeout_seconds=5):
        self.close_calls += 1
        self.events.append("publisher.close")
        result = self.close_results.pop(0) if self.close_results else True
        if result:
            self.state = "stopped"
        return result

    def status_snapshot(self):
        return {
            "state": self.state,
            "publish_successes": 1,
            "publish_failures": 0,
            "retire_failures": 0,
            "retired": self.state == "stopped",
            "last_success_age_seconds": 0.0,
        }


def verifier(token):
    if token != "synthetic-metrics-token":
        raise TokenVerificationError()
    return {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "exp": 200,
        "sub": "metrics-reviewer",
        "tenant": "synthetic-ops",
        "role": "supervisor",
        "stations": ["synthetic-station"],
    }


def invoke(app):
    environ = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": PATH,
        "QUERY_STRING": "",
        "CONTENT_LENGTH": "0",
        "wsgi.input": BytesIO(b""),
        "HTTP_AUTHORIZATION": "Bearer synthetic-metrics-token",
    }
    response = {}

    def start_response(status, headers):
        response["status"] = int(status.split()[0])
        response["headers"] = dict(headers)

    response["body"] = b"".join(app(environ, start_response))
    return response


class OperationsMetricsHostTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.observed = FakePool("observed", self.events)
        self.metrics = FakePool("metrics", self.events)
        self.publisher = None

    def make_host(self, **overrides):
        values = {
            "observed_pool": self.observed,
            "metrics_pool": self.metrics,
            "reconciliation_monitor": FakeMonitor(),
            "verifier": verifier,
            "issuer": ISSUER,
            "audience": AUDIENCE,
            "emit": lambda _event: None,
            "expected_schema": "fuelops_test",
            "reader_tenant": "synthetic-ops",
            "reader_actor": "metrics-reviewer",
            "identity_clock": lambda: 100,
        }
        values.update(overrides)
        return OperationsMetricsHost(**values)

    def patch_publisher(self):
        context = patch(
            "postgres.operations_metrics_host.WorkerMetricsPublisher",
            side_effect=lambda *args, **kwargs: self._make_publisher(*args, **kwargs),
        )
        return context

    def _make_publisher(self, *args, **kwargs):
        self.publisher = FakePublisher(*args, **kwargs)
        return self.publisher

    def test_start_requires_current_migrations_and_can_retry(self):
        with self.patch_publisher(), patch(
            "postgres.operations_metrics_host.plan_migrations",
            return_value={"status": "pending"},
        ) as preflight:
            host = self.make_host()
            with self.assertRaisesRegex(RuntimeError, "operations_metrics_schema_not_current"):
                host.start()
            self.assertEqual(self.publisher.start_calls, 0)
            self.assertEqual(host.status_snapshot()["state"], "new")
            preflight.assert_called_once()

            preflight.return_value = {"status": "current"}
            self.assertIs(host.start(), host)
            self.assertEqual(self.publisher.start_calls, 1)
            self.assertEqual(host.status_snapshot()["state"], "running")
            self.assertTrue(host.close())
        self.assertEqual(self.events, [
            "publisher.start", "publisher.close", "observed.close", "metrics.close",
        ])

    def test_authenticated_gateway_uses_shared_aggregator_only_when_running(self):
        aggregate = {
            "pool_snapshot": pool_snapshot(),
            "worker_count": 2,
        }
        with self.patch_publisher(), patch(
            "postgres.operations_metrics_host.plan_migrations",
            return_value={"status": "current"},
        ), patch(
            "postgres.operations_metrics_host.aggregate_worker_snapshots",
            return_value=aggregate,
        ) as read:
            host = self.make_host()
            before_start = invoke(host)
            self.assertEqual(before_start["status"], 503)
            self.assertEqual(self.metrics.leases, 0)
            self.assertEqual(read.call_count, 0)

            host.start()
            response = invoke(host)
            self.assertEqual(response["status"], 200)
            body = response["body"].decode("utf-8")
            self.assertIn("fuelops_postgres_pool_workers 2", body)
            self.assertEqual(self.metrics.leases, 2)  # preflight plus one scrape
            read.assert_called_once_with(
                self.metrics.connection, stale_after_seconds=90,
            )
            self.assertTrue(host.close())
            after_close = invoke(host)
            self.assertEqual(after_close["status"], 503)

    def test_close_keeps_pools_open_while_publisher_is_running(self):
        with self.patch_publisher(), patch(
            "postgres.operations_metrics_host.plan_migrations",
            return_value={"status": "current"},
        ):
            host = self.make_host()
            host.start()
            self.publisher.close_results = [False, True]
            self.assertFalse(host.close(timeout_seconds=0.02))
            self.assertEqual(self.observed.close_calls, 0)
            self.assertEqual(self.metrics.close_calls, 0)
            self.assertEqual(host.status_snapshot()["state"], "closing")
            self.assertTrue(host.close(timeout_seconds=1))
            self.assertEqual(self.events[-2:], ["observed.close", "metrics.close"])

    def test_close_drains_inflight_scrape_before_closing_pools(self):
        entered = threading.Event()
        release = threading.Event()
        aggregate = {"pool_snapshot": pool_snapshot(), "worker_count": 1}

        def blocked_aggregate(_connection, *, stale_after_seconds):
            entered.set()
            release.wait(2)
            return aggregate

        with self.patch_publisher(), patch(
            "postgres.operations_metrics_host.plan_migrations",
            return_value={"status": "current"},
        ), patch(
            "postgres.operations_metrics_host.aggregate_worker_snapshots",
            side_effect=blocked_aggregate,
        ):
            host = self.make_host()
            host.start()
            worker = threading.Thread(target=host.aggregate_pool_metrics)
            worker.start()
            self.assertTrue(entered.wait(1))
            self.assertFalse(host.close(timeout_seconds=0.02))
            self.assertEqual(self.observed.close_calls, 0)
            self.assertEqual(self.metrics.close_calls, 0)
            release.set()
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertTrue(host.close(timeout_seconds=1))
        self.assertEqual(self.events[-3:], [
            "publisher.close", "observed.close", "metrics.close",
        ])

    def test_pool_topology_and_schema_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "metrics_pool_must_be_separate"):
            self.make_host(metrics_pool=self.observed)
        with self.assertRaisesRegex(ValueError, "expected_schema_invalid"):
            self.make_host(expected_schema="Bad Schema")


if __name__ == "__main__":
    unittest.main()
