"""Monotonic request budget for the synthetic correction gateway."""
import math
import time

from stock_api import ApiError


class RequestDeadline:
    """One trusted budget shared by acquisition, retries and SQL."""

    def __init__(self, timeout, *, clock=time.monotonic):
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or
                not math.isfinite(timeout) or not 0 < timeout <= 30 or
                not callable(clock)):
            raise ValueError("request timeout must be finite and between 0 and 30 seconds")
        self._clock = clock
        self._end = clock() + float(timeout)

    def remaining(self):
        remaining = self._end - self._clock()
        if remaining <= 0:
            raise ApiError(503, "request_deadline_exceeded")
        return remaining

    def milliseconds(self, maximum):
        # Never round up a sub-millisecond budget into a SQL wait.
        value = min(maximum, int(self.remaining() * 1000))
        if value < 1:
            raise ApiError(503, "request_deadline_exceeded")
        return value
