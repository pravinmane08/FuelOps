"""Process-local synthetic reconciliation alert policy.

Not a durable audit log or production alerting service. Retains only fixed
outcome counters in one monotonic tumbling window, never request data.
"""
import math
import threading
import time

_ALERTABLE = frozenset(("conflict", "not_observed", "unavailable", "non_fresh"))


class ReconciliationMonitor:
    """Emit at most one alert per adverse outcome per bounded window."""

    def __init__(self, emit, *, threshold=3, window_seconds=60,
                 clock=time.monotonic):
        if not callable(emit) or not callable(clock):
            raise ValueError("emit and clock must be callable")
        if (isinstance(threshold, bool) or not isinstance(threshold, int)
                or not 1 <= threshold <= 1000):
            raise ValueError("threshold must be an integer from 1 to 1000")
        if (isinstance(window_seconds, bool)
                or not isinstance(window_seconds, (int, float))
                or not math.isfinite(window_seconds)
                or not 0 < window_seconds <= 3600):
            raise ValueError("window must be greater than 0 and at most 3600 seconds")
        self.emit = emit
        self.threshold = threshold
        self.window_seconds = window_seconds
        self.clock = clock
        self._lock = threading.Lock()
        self._started = None
        self._last = None
        self._counts = {outcome: 0 for outcome in _ALERTABLE}

    def _now(self):
        try:
            now = self.clock()
            if (not isinstance(now, bool) and isinstance(now, (int, float))
                    and math.isfinite(now)):
                return now
        except Exception:
            pass
        return None

    def __call__(self, outcome):
        """Observe one fixed outcome without retaining request data."""
        if not isinstance(outcome, str) or outcome not in _ALERTABLE:
            return
        alert = None
        with self._lock:
            now = self._now()
            if now is None or (self._last is not None and now < self._last):
                return
            self._last = now
            if self._started is None or now - self._started >= self.window_seconds:
                self._started = now
                for key in self._counts:
                    self._counts[key] = 0
            previous = self._counts[outcome]
            if previous < self.threshold:
                self._counts[outcome] = previous + 1
                if self._counts[outcome] == self.threshold:
                    alert = {
                        "event": "correction_reconciliation_alert",
                        "outcome": outcome,
                        "count": self.threshold,
                        "window_seconds": self.window_seconds,
                    }
        # Never call an injected sink while holding the counter lock.
        if alert is not None:
            try:
                self.emit(alert)
            except Exception:
                pass


    def metrics_snapshot(self):
        """Return a fresh, fixed-schema snapshot of the active synthetic window.

        Counts are process-local gauges that reset with the tumbling window.
        The snapshot never includes request, identity, station or exception data.
        """
        with self._lock:
            return {
                "threshold": self.threshold,
                "window_seconds": self.window_seconds,
                "window_active": self._started is not None,
                "counts": {
                    outcome: self._counts[outcome]
                    for outcome in sorted(_ALERTABLE)
                },
            }
