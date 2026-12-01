"""Opt-in bounded publisher for cross-worker PostgreSQL pool snapshots.

The publisher is deliberately separate from the WSGI app. A host starts it
only after migrations are applied and closes it before either pool is closed.
"""
import math
import threading
import time
from uuid import UUID, uuid4

from postgres.metrics_aggregation import (
    publish_worker_snapshot,
    retire_worker_snapshot,
)
from postgres.metrics_exposition import render_prometheus_pool_metrics


_MIN_STALE_SECONDS = 5
_MAX_STALE_SECONDS = 3600
_MIN_INTERVAL_SECONDS = 0.1
_MAX_INTERVAL_SECONDS = 300.0
_MAX_CLOSE_TIMEOUT_SECONDS = 30.0


def _worker_instance_id(value):
    if not isinstance(value, str):
        raise ValueError("worker_instance_id_invalid")
    try:
        parsed = UUID(value)
    except (ValueError, AttributeError, TypeError):
        raise ValueError("worker_instance_id_invalid") from None
    if parsed.int == 0 or str(parsed) != value:
        raise ValueError("worker_instance_id_invalid")
    return value


def _stale_after_seconds(value):
    if (type(value) is not int
            or not _MIN_STALE_SECONDS <= value <= _MAX_STALE_SECONDS):
        raise ValueError("stale_after_seconds_invalid")
    return value


def _interval_seconds(value, stale_after):
    if (isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not _MIN_INTERVAL_SECONDS <= value <= _MAX_INTERVAL_SECONDS
            or value > stale_after / 3):
        raise ValueError("interval_seconds_invalid")
    return float(value)


def _close_timeout(value):
    if (isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not 0.01 <= value <= _MAX_CLOSE_TIMEOUT_SECONDS):
        raise ValueError("close_timeout_invalid")
    return float(value)


class WorkerMetricsPublisher:
    """Publish one worker's pool snapshot on a bounded background cadence.

    observed_pool is the pool being measured. metrics_write_pool must be a
    separate bounded pool used only to persist and retire snapshots. This
    avoids counting the publisher's own database lease in the observed pool.

    Construction is inert. Call start() explicitly after migration 0014 is
    available. close() waits for an in-flight publish before retiring the
    worker row. No callback errors or worker identifiers are exposed by
    status_snapshot().
    """

    def __init__(
        self,
        observed_pool,
        metrics_write_pool,
        *,
        interval_seconds=20,
        stale_after_seconds=90,
        worker_instance_id=None,
    ):
        if observed_pool is metrics_write_pool:
            raise ValueError("metrics_write_pool_must_be_separate")
        snapshot = getattr(observed_pool, "metrics_snapshot", None)
        lease = getattr(metrics_write_pool, "lease", None)
        if not callable(snapshot) or not callable(lease):
            raise ValueError("pool_interfaces_invalid")

        self._stale_after = _stale_after_seconds(stale_after_seconds)
        self._interval = _interval_seconds(interval_seconds, self._stale_after)
        self._worker_id = _worker_instance_id(
            str(uuid4()) if worker_instance_id is None else worker_instance_id
        )
        self._observed_pool = observed_pool
        self._write_pool = metrics_write_pool
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = None
        self._state = "new"
        self._publish_attempted = False
        self._retire_attempted = False
        self._retired = False
        self._publish_successes = 0
        self._publish_failures = 0
        self._retire_failures = 0
        self._last_success_at = None

    def start(self):
        """Start the daemon publisher once; the first snapshot is immediate."""
        with self._lock:
            if self._state != "new":
                raise RuntimeError("publisher_already_started_or_closed")
            self._state = "running"
            self._thread = threading.Thread(
                target=self._run,
                name="fuelops-metrics-publisher",
                daemon=True,
            )
            try:
                self._thread.start()
            except Exception:
                self._state = "stopped"
                raise RuntimeError("publisher_start_failed") from None
        return self

    def _publish_once(self):
        with self._lock:
            self._publish_attempted = True
        try:
            snapshot = self._observed_pool.metrics_snapshot()
            if type(snapshot) is not dict or snapshot.get("closed") is not False:
                raise ValueError("worker_pool_snapshot_unavailable")
            render_prometheus_pool_metrics(snapshot)
            with self._write_pool.lease() as connection:
                publish_worker_snapshot(
                    connection,
                    self._worker_id,
                    snapshot,
                    stale_after_seconds=self._stale_after,
                )
        except Exception:
            with self._lock:
                self._publish_failures += 1
        else:
            with self._lock:
                self._publish_successes += 1
                self._last_success_at = time.monotonic()

    def _retire_once(self):
        with self._lock:
            if not self._publish_attempted or self._retire_attempted:
                return
            self._retire_attempted = True
        try:
            with self._write_pool.lease() as connection:
                retire_worker_snapshot(connection, self._worker_id)
        except Exception:
            with self._lock:
                self._retire_failures += 1
        else:
            with self._lock:
                self._retired = True

    def _run(self):
        try:
            if not self._stop.is_set():
                self._publish_once()
            while not self._stop.wait(self._interval):
                self._publish_once()
        finally:
            self._retire_once()
            with self._lock:
                self._state = "stopped"

    def close(self, *, timeout_seconds=5):
        """Stop publishing and wait for retirement; return False if incomplete.

        A timed-out close never races retirement against an in-flight publish.
        The host must keep the write pool alive while state is running. If the
        process dies abruptly, PostgreSQL freshness expiry is the cleanup
        fallback.
        """
        timeout = _close_timeout(timeout_seconds)
        with self._lock:
            if self._state == "new":
                self._state = "stopped"
                self._stop.set()
                return True
            thread = self._thread
        self._stop.set()
        if thread is threading.current_thread():
            return False
        thread.join(timeout)
        with self._lock:
            finished = not thread.is_alive()
            retirement_complete = (
                not self._publish_attempted or self._retired
            )
        return finished and retirement_complete

    def status_snapshot(self):
        """Return counts and lifecycle state without worker IDs or error text."""
        now = time.monotonic()
        with self._lock:
            last_age = (
                None if self._last_success_at is None
                else round(max(0.0, now - self._last_success_at), 3)
            )
            return {
                "state": self._state,
                "publish_successes": self._publish_successes,
                "publish_failures": self._publish_failures,
                "retire_failures": self._retire_failures,
                "retired": self._retired,
                "last_success_age_seconds": last_age,
            }
