"""Synthetic lifecycle tests for the cross-worker metrics publisher."""
from contextlib import contextmanager
import threading
import unittest
from unittest.mock import patch

from postgres.metrics_publisher import WorkerMetricsPublisher


WORKER_ID = "33333333-3333-4333-8333-333333333333"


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


class FakeObservedPool:
    def __init__(self, snapshot=None):
        self.snapshot = pool_snapshot() if snapshot is None else snapshot
        self.called = threading.Event()
        self.calls = 0

    def metrics_snapshot(self):
        self.calls += 1
        self.called.set()
        return self.snapshot


class FakeMetricsWritePool:
    def __init__(self):
        self.leases = 0

    @contextmanager
    def lease(self):
        self.leases += 1
        yield object()


class WorkerMetricsPublisherTests(unittest.TestCase):
    def make_publisher(self, observed=None, writer=None, **kwargs):
        observed = observed or FakeObservedPool()
        writer = writer or FakeMetricsWritePool()
        publisher = WorkerMetricsPublisher(
            observed,
            writer,
            interval_seconds=0.1,
            stale_after_seconds=30,
            worker_instance_id=WORKER_ID,
            **kwargs,
        )
        return publisher, observed, writer

    def test_publishes_immediately_and_repeats_then_retires_once(self):
        publisher, observed, writer = self.make_publisher()
        published = []
        retired = []
        second_publish = threading.Event()

        def publish(connection, worker_id, snapshot, *, stale_after_seconds):
            published.append((worker_id, snapshot, stale_after_seconds))
            if len(published) >= 2:
                second_publish.set()

        with patch(
            "postgres.metrics_publisher.publish_worker_snapshot",
            side_effect=publish,
        ), patch(
            "postgres.metrics_publisher.retire_worker_snapshot",
            side_effect=lambda connection, worker_id: retired.append(worker_id),
        ):
            publisher.start()
            self.assertTrue(second_publish.wait(2))
            self.assertTrue(publisher.close(timeout_seconds=2))

        self.assertGreaterEqual(len(published), 2)
        self.assertTrue(all(item[0] == WORKER_ID for item in published))
        self.assertTrue(all(item[1] == pool_snapshot() for item in published))
        self.assertTrue(all(item[2] == 30 for item in published))
        self.assertEqual(retired, [WORKER_ID])
        self.assertEqual(writer.leases, len(published) + 1)
        status = publisher.status_snapshot()
        self.assertEqual(status["state"], "stopped")
        self.assertEqual(status["publish_successes"], len(published))
        self.assertEqual(status["publish_failures"], 0)
        self.assertTrue(status["retired"])
        self.assertNotIn(WORKER_ID, repr(status))

    def test_close_timeout_never_retires_during_an_inflight_publish(self):
        publisher, observed, _writer = self.make_publisher()
        publish_started = threading.Event()
        release_publish = threading.Event()
        retired = []

        def blocked_publish(connection, worker_id, snapshot, *, stale_after_seconds):
            publish_started.set()
            release_publish.wait(2)

        with patch(
            "postgres.metrics_publisher.publish_worker_snapshot",
            side_effect=blocked_publish,
        ), patch(
            "postgres.metrics_publisher.retire_worker_snapshot",
            side_effect=lambda connection, worker_id: retired.append(worker_id),
        ):
            publisher.start()
            self.assertTrue(publish_started.wait(1))
            self.assertFalse(publisher.close(timeout_seconds=0.02))
            self.assertEqual(retired, [])
            release_publish.set()
            self.assertTrue(publisher.close(timeout_seconds=2))

        self.assertEqual(retired, [WORKER_ID])
        self.assertTrue(publisher.status_snapshot()["retired"])

    def test_publish_failure_is_counted_without_leaking_exception_details(self):
        publisher, observed, _writer = self.make_publisher()
        retired = []

        def fail_publish(*_args, **_kwargs):
            raise RuntimeError("synthetic-secret-provider-detail")

        with patch(
            "postgres.metrics_publisher.publish_worker_snapshot",
            side_effect=fail_publish,
        ), patch(
            "postgres.metrics_publisher.retire_worker_snapshot",
            side_effect=lambda connection, worker_id: retired.append(worker_id),
        ):
            publisher.start()
            self.assertTrue(observed.called.wait(1))
            self.assertTrue(publisher.close(timeout_seconds=2))

        status = publisher.status_snapshot()
        self.assertEqual(status["publish_failures"], 1)
        self.assertEqual(status["retire_failures"], 0)
        self.assertTrue(status["retired"])
        self.assertEqual(retired, [WORKER_ID])
        self.assertNotIn("synthetic-secret-provider-detail", repr(status))

    def test_closed_pool_snapshot_is_rejected_before_publish(self):
        snapshot = pool_snapshot()
        snapshot["closed"] = True
        publisher, observed, _writer = self.make_publisher(
            observed=FakeObservedPool(snapshot),
        )
        published = []
        retired = []

        with patch(
            "postgres.metrics_publisher.publish_worker_snapshot",
            side_effect=lambda *args, **kwargs: published.append(args),
        ), patch(
            "postgres.metrics_publisher.retire_worker_snapshot",
            side_effect=lambda connection, worker_id: retired.append(worker_id),
        ):
            publisher.start()
            self.assertTrue(observed.called.wait(1))
            self.assertTrue(publisher.close(timeout_seconds=2))

        self.assertEqual(published, [])
        self.assertEqual(retired, [WORKER_ID])
        self.assertEqual(publisher.status_snapshot()["publish_failures"], 1)

    def test_retirement_failure_is_reported_and_close_returns_false(self):
        publisher, observed, _writer = self.make_publisher()

        with patch(
            "postgres.metrics_publisher.publish_worker_snapshot",
        ), patch(
            "postgres.metrics_publisher.retire_worker_snapshot",
            side_effect=RuntimeError("synthetic-secret-retirement-detail"),
        ):
            publisher.start()
            self.assertTrue(observed.called.wait(1))
            self.assertFalse(publisher.close(timeout_seconds=2))

        status = publisher.status_snapshot()
        self.assertEqual(status["state"], "stopped")
        self.assertEqual(status["retire_failures"], 1)
        self.assertFalse(status["retired"])
        self.assertNotIn("synthetic-secret-retirement-detail", repr(status))

    def test_configuration_and_lifecycle_are_bounded_and_one_shot(self):
        observed = FakeObservedPool()
        writer = FakeMetricsWritePool()
        with self.assertRaisesRegex(ValueError, "metrics_write_pool_must_be_separate"):
            WorkerMetricsPublisher(observed, observed)
        with self.assertRaisesRegex(ValueError, "interval_seconds_invalid"):
            WorkerMetricsPublisher(
                observed, writer, interval_seconds=10.1, stale_after_seconds=30,
            )
        with self.assertRaisesRegex(ValueError, "worker_instance_id_invalid"):
            WorkerMetricsPublisher(
                observed, writer, worker_instance_id="not-a-uuid",
            )
        with self.assertRaisesRegex(ValueError, "stale_after_seconds_invalid"):
            WorkerMetricsPublisher(
                observed, writer, stale_after_seconds=4,
            )

        publisher, _observed, _writer = self.make_publisher()
        self.assertTrue(publisher.close())
        with self.assertRaisesRegex(RuntimeError, "publisher_already_started_or_closed"):
            publisher.start()


if __name__ == "__main__":
    unittest.main()
