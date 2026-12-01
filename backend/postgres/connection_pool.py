"""Bounded synthetic PostgreSQL connection leases for the correction gateway.

This is a reference capacity boundary, not a production pool. The injected
factory owns a fixed trusted DSN, search_path, isolation and connect timeout.
No request data is accepted. A lease is exclusive and is reusable only when
the connection is open, unbroken and transaction-idle at release.
"""
from contextlib import contextmanager
import math
import threading
import time

from stock_api import ApiError


class SyntheticConnectionPool:
    """Bounded, synchronous lease provider with fail-closed backpressure.

    The acquisition timeout bounds waiting for capacity, not the factory's
    connection establishment. The trusted factory receives the same deadline and must bound its own connect
    operation. Closing the pool wakes waiters and closes idle connections;
    outstanding leases close on release rather than being interrupted.
    """

    def __init__(self, connect, *, max_size=2, acquire_timeout=0.25):
        if not callable(connect):
            raise ValueError("connect must be callable")
        if isinstance(max_size, bool) or not isinstance(max_size, int) or not 1 <= max_size <= 32:
            raise ValueError("max_size must be between 1 and 32")
        if (isinstance(acquire_timeout, bool) or
                not isinstance(acquire_timeout, (int, float)) or
                not math.isfinite(acquire_timeout) or not 0 < acquire_timeout <= 30):
            raise ValueError("acquire_timeout must be finite and between 0 and 30 seconds")
        self._connect = connect
        self._max_size = max_size
        self._timeout = float(acquire_timeout)
        self._condition = threading.Condition()
        self._idle = []
        # Includes idle, leased and in-progress connection reservations.
        self._total = 0
        self._closed = False
        # Counts are process-local and deliberately contain no connection,
        # tenant, actor, DSN, exception or request identifiers.
        self._leased = 0
        self._creating = 0
        self._waiting = 0
        self._acquisitions = 0
        self._created = 0
        self._reused = 0
        self._waits = 0
        self._acquire_timeouts = 0
        self._connect_failures = 0
        self._discarded = 0
        self._closed_idle = 0

    @staticmethod
    def _usable(connection):
        try:
            return (not connection.closed and not connection.broken and
                    connection.info.transaction_status.name == "IDLE")
        except (AttributeError, TypeError):
            return False

    @staticmethod
    def _close(connection):
        try:
            connection.close()
        except Exception:
            # A discarded connection must never be returned to the pool.
            pass

    def _acquire(self, deadline=None):
        capacity_until = time.monotonic() + self._timeout
        while True:
            if deadline is not None:
                deadline.remaining()
            stale = None
            create = False
            with self._condition:
                if self._closed:
                    raise ApiError(503, "connection_pool_closed")
                if self._idle:
                    connection = self._idle.pop()
                    if self._usable(connection):
                        self._leased += 1
                        self._reused += 1
                        self._acquisitions += 1
                        return connection
                    self._total -= 1
                    self._discarded += 1
                    stale = connection
                    self._condition.notify()
                elif self._total < self._max_size:
                    self._total += 1
                    self._creating += 1
                    create = True
                else:
                    remaining = capacity_until - time.monotonic()
                    if deadline is not None:
                        remaining = min(remaining, deadline.remaining())
                    if remaining <= 0:
                        self._acquire_timeouts += 1
                        raise ApiError(503, "connection_pool_exhausted")
                    self._waiting += 1
                    self._waits += 1
                    try:
                        self._condition.wait(remaining)
                    finally:
                        self._waiting -= 1
            if stale is not None:
                self._close(stale)
                continue
            if create:
                try:
                    connection = self._connect(deadline=deadline)
                except ApiError:
                    with self._condition:
                        self._total -= 1
                        self._creating -= 1
                        self._connect_failures += 1
                        self._condition.notify()
                    raise
                except Exception:
                    with self._condition:
                        self._total -= 1
                        self._creating -= 1
                        self._connect_failures += 1
                        self._condition.notify()
                    raise ApiError(503, "connection_unavailable") from None
                if deadline is not None:
                    try:
                        deadline.remaining()
                    except ApiError:
                        self._close(connection)
                        with self._condition:
                            self._total -= 1
                            self._creating -= 1
                            self._discarded += 1
                            self._condition.notify()
                        raise
                if not self._usable(connection):
                    self._close(connection)
                    with self._condition:
                        self._total -= 1
                        self._creating -= 1
                        self._connect_failures += 1
                        self._discarded += 1
                        self._condition.notify()
                    raise ApiError(503, "connection_unavailable")
                with self._condition:
                    self._creating -= 1
                    if not self._closed:
                        self._leased += 1
                        self._acquisitions += 1
                        self._created += 1
                        return connection
                    self._total -= 1
                    self._discarded += 1
                    self._condition.notify_all()
                self._close(connection)
                raise ApiError(503, "connection_pool_closed")

    def _release(self, connection, reusable):
        with self._condition:
            self._leased -= 1
            if self._closed or not reusable or not self._usable(connection):
                self._total -= 1
                self._discarded += 1
                discard = True
            else:
                self._idle.append(connection)
                discard = False
            self._condition.notify()
        if discard:
            self._close(connection)

    def metrics_snapshot(self):
        """Return a bounded, secret-safe process-local capacity snapshot.

        This is an in-process diagnostic only. It is not an HTTP endpoint,
        telemetry sink, durable metric or production monitoring integration.
        The returned nested mapping is a fresh copy and contains counts only.
        """
        with self._condition:
            return {
                "max_size": self._max_size,
                "total": self._total,
                "idle": len(self._idle),
                "leased": self._leased,
                "creating": self._creating,
                "waiting": self._waiting,
                "closed": self._closed,
                "counters": {
                    "acquisitions": self._acquisitions,
                    "created": self._created,
                    "reused": self._reused,
                    "waits": self._waits,
                    "acquire_timeouts": self._acquire_timeouts,
                    "connect_failures": self._connect_failures,
                    "discarded": self._discarded,
                    "closed_idle": self._closed_idle,
                },
            }

    @contextmanager
    def lease(self, *, deadline=None):
        """Yield one exclusive connection; discard it after exceptional work."""
        connection = self._acquire(deadline)
        try:
            yield connection
        except BaseException:
            self._release(connection, False)
            raise
        else:
            self._release(connection, True)

    def close(self):
        """Stop acquisition and close idle connections; active leases drain."""
        with self._condition:
            if self._closed:
                return
            self._closed = True
            idle, self._idle = self._idle, []
            self._total -= len(idle)
            self._closed_idle += len(idle)
            self._condition.notify_all()
        for connection in idle:
            self._close(connection)
