"""Opt-in service lifecycle composition for shared operations metrics.

This module owns the observed pool, the separate metrics read/write pool, the
cross-worker publisher, and the authenticated WSGI metrics gateway. It opens
no listener and starts no background work until start() is called explicitly.
"""
import math
import re
import threading
import time

from postgres.metrics_aggregation import aggregate_worker_snapshots
from postgres.metrics_gateway import application as metrics_application
from postgres.metrics_publisher import WorkerMetricsPublisher
from postgres.migration_plan import plan_migrations

_SCHEMA = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")
_MIN_CLOSE_TIMEOUT = 0.01
_MAX_CLOSE_TIMEOUT = 30.0


def _close_timeout(value):
    if (isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not _MIN_CLOSE_TIMEOUT <= value <= _MAX_CLOSE_TIMEOUT):
        raise ValueError("close_timeout_invalid")
    return float(value)


class OperationsMetricsHost:
    """Own the opt-in worker publisher and authenticated metrics WSGI app.

    observed_pool is the application pool being measured. metrics_pool is a
    separate bounded pool used for publisher writes and authenticated scrape
    reads. The host closes both pools, but never creates or binds a listener.

    start() performs a read-only checksum/schema preflight and starts the
    publisher only when every repository migration is current. close() stops
    the publisher, drains active aggregate reads, then closes the observed
    pool followed by the metrics pool. If the publisher or a scrape is still
    active at the timeout, both pools remain available for a later close().
    """

    def __init__(
        self,
        observed_pool,
        metrics_pool,
        reconciliation_monitor,
        verifier,
        issuer,
        audience,
        emit,
        *,
        expected_schema,
        reader_tenant,
        reader_actor,
        interval_seconds=20,
        stale_after_seconds=90,
        identity_clock=time.time,
        telemetry_clock=time.monotonic,
    ):
        if observed_pool is metrics_pool:
            raise ValueError("metrics_pool_must_be_separate")
        if (not callable(getattr(observed_pool, "metrics_snapshot", None))
                or not callable(getattr(observed_pool, "close", None))):
            raise ValueError("observed_pool_interface_invalid")
        if (not callable(getattr(metrics_pool, "lease", None))
                or not callable(getattr(metrics_pool, "close", None))):
            raise ValueError("metrics_pool_interface_invalid")
        if not isinstance(expected_schema, str) or not _SCHEMA.fullmatch(expected_schema):
            raise ValueError("expected_schema_invalid")

        self._observed_pool = observed_pool
        self._metrics_pool = metrics_pool
        self._expected_schema = expected_schema
        self._stale_after_seconds = stale_after_seconds
        self._condition = threading.Condition()
        self._close_lock = threading.Lock()
        self._state = "new"
        self._active_scrapes = 0
        self._observed_pool_closed = False
        self._metrics_pool_closed = False
        self._close_result = None

        self._publisher = WorkerMetricsPublisher(
            observed_pool,
            metrics_pool,
            interval_seconds=interval_seconds,
            stale_after_seconds=stale_after_seconds,
        )
        self._application = metrics_application(
            None,
            reconciliation_monitor,
            verifier,
            issuer,
            audience,
            emit,
            reader_tenant=reader_tenant,
            reader_actor=reader_actor,
            aggregate_pool_metrics=self.aggregate_pool_metrics,
            identity_clock=identity_clock,
            telemetry_clock=telemetry_clock,
        )

    def __call__(self, environ, start_response):
        """Delegate WSGI requests to the authenticated metrics gateway."""
        return self._application(environ, start_response)

    def start(self):
        """Verify all migrations are current, then start the publisher once."""
        with self._condition:
            if self._state != "new":
                raise RuntimeError("operations_metrics_host_not_startable")
            self._state = "starting"

        try:
            with self._metrics_pool.lease() as connection:
                # plan_migrations is read-only. The transaction keeps the
                # connection lease idle when it returns to the bounded pool.
                with connection.transaction():
                    plan = plan_migrations(
                        connection, expected_schema=self._expected_schema,
                    )
            if type(plan) is not dict or plan.get("status") != "current":
                raise RuntimeError("operations_metrics_schema_not_current")
        except Exception:
            with self._condition:
                self._state = "new"
                self._condition.notify_all()
            raise RuntimeError("operations_metrics_schema_not_current") from None

        try:
            self._publisher.start()
        except Exception:
            with self._condition:
                self._state = "failed"
                self._condition.notify_all()
            raise RuntimeError("operations_metrics_publisher_start_failed") from None

        with self._condition:
            self._state = "running"
            self._condition.notify_all()
        return self

    def aggregate_pool_metrics(self):
        """Read one bounded shared snapshot after gateway authorization."""
        with self._condition:
            if self._state != "running":
                raise RuntimeError("operations_metrics_host_not_running")
            self._active_scrapes += 1
        try:
            with self._metrics_pool.lease() as connection:
                return aggregate_worker_snapshots(
                    connection,
                    stale_after_seconds=self._stale_after_seconds,
                )
        finally:
            with self._condition:
                self._active_scrapes -= 1
                self._condition.notify_all()

    def close(self, *, timeout_seconds=5):
        """Stop background work, drain reads, and close both owned pools.

        False means cleanup is incomplete or publisher retirement failed.
        When the publisher is still running or an aggregate read has not
        drained, neither pool is closed; call close() again after it settles.
        A stopped publisher with failed retirement is safe to close because
        PostgreSQL freshness expiry remains the bounded stale-row fallback.
        """
        timeout = _close_timeout(timeout_seconds)
        deadline = time.monotonic() + timeout

        with self._close_lock:
            with self._condition:
                while self._state == "starting":
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._condition.wait(remaining)
                if self._state == "closed":
                    return self._close_result
                self._state = "closing"

            remaining = max(_MIN_CLOSE_TIMEOUT, deadline - time.monotonic())
            try:
                publisher_closed = self._publisher.close(
                    timeout_seconds=min(_MAX_CLOSE_TIMEOUT, remaining),
                )
                publisher_status = self._publisher.status_snapshot()
            except Exception:
                return False

            if publisher_status.get("state") == "running":
                return False

            with self._condition:
                while self._active_scrapes:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._condition.wait(remaining)

            close_errors = False
            if not self._observed_pool_closed:
                try:
                    self._observed_pool.close()
                    self._observed_pool_closed = True
                except Exception:
                    close_errors = True
            if not self._metrics_pool_closed:
                try:
                    self._metrics_pool.close()
                    self._metrics_pool_closed = True
                except Exception:
                    close_errors = True

            with self._condition:
                all_pools_closed = (
                    self._observed_pool_closed and self._metrics_pool_closed
                )
                if all_pools_closed:
                    self._state = "closed"
                    self._close_result = bool(publisher_closed and not close_errors)
                    self._condition.notify_all()
                    return self._close_result
                self._state = "closing"
                self._condition.notify_all()
                return False

    def status_snapshot(self):
        """Return lifecycle counters only; never expose worker or DB details."""
        with self._condition:
            state = self._state
            active_scrapes = self._active_scrapes
            observed_closed = self._observed_pool_closed
            metrics_closed = self._metrics_pool_closed
        return {
            "state": state,
            "active_scrapes": active_scrapes,
            "observed_pool_closed": observed_closed,
            "metrics_pool_closed": metrics_closed,
            "publisher": self._publisher.status_snapshot(),
        }
