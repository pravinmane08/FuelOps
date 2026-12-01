"""Secret-safe, synthetic WSGI request telemetry.

Wrap the complete application (including identity middleware) so rejected
requests are observed too. The injected sink receives only a fixed event
schema; never pass the WSGI environ, headers, body, exception or claims.
This is a reference adapter, not a durable production audit system.
"""
import math
import re
import time
import uuid

_STATUS = re.compile(r"^([1-5][0-9]{2}) ")
_METHODS = frozenset(("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"))


def route_template(path):
    """Classify known routes without retaining any caller-controlled segment."""
    if not isinstance(path, str) or len(path) > 1024:
        return "unmatched"
    parts = path.strip("/").split("/")
    if parts == ["v1", "operations", "metrics"]:
        return "operations.metrics"
    if parts == ["v1", "reconciliation", "alerts", "review"]:
        return "reconciliation.alert_review"
    if parts == ["v1", "reconciliation", "alerts", "dead-letters"]:
        return "reconciliation.alert_dead_letter"
    if parts in (
            ["v1", "reconciliation", "alerts", "dead-letters", "requeue"],
            ["v1", "reconciliation", "alerts", "dead-letters", "history"],
    ):
        return "reconciliation.alert_dead_letter"
    if len(parts) not in (4, 5, 6, 7) or parts[:2] != ["v1", "stations"]:
        return "unmatched"
    if len(parts) == 4 and parts[3] == "movements":
        return "stock.movement"
    if len(parts) == 5 and parts[3] == "stock":
        return "stock.balance"
    if parts[3] == "shifts":
        if len(parts) == 4:
            return "shift.list"
        if len(parts) == 5:
            return {
                "open": "shift.open", "close": "shift.close",
                "approve": "shift.approve", "correct": "shift.correct",
            }.get(parts[4], "shift.read")
        if len(parts) == 7 and parts[5:] == ["correction", "outcome"]:
            return "shift.correction_outcome"
        if len(parts) == 6 and parts[5] in ("lifecycle", "correction"):
            return "shift." + parts[5]
    return "unmatched"


class _ObservedIterable:
    """Finish exactly once, including when a server closes without iterating."""

    def __init__(self, iterable, state, finish):
        self.iterable = iterable
        self.state = state
        self.finish = finish
        self.closed = False

    def __iter__(self):
        try:
            yield from self.iterable
        except BaseException:
            self.state["failed"] = True
            raise
        finally:
            self.close()

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            close = getattr(self.iterable, "close", None)
            if close is not None:
                close()
        except BaseException:
            self.state["failed"] = True
            raise
        finally:
            self.finish()


class RequestTelemetry:
    """Emit one bounded, secret-safe event per completed WSGI request.

    The sink is best-effort: a sink failure must not change an API response.
    Exceptions from the application still propagate to the hosting server.
    """

    def __init__(self, app, emit, *, clock=time.monotonic):
        if not all(callable(value) for value in (app, emit, clock)):
            raise ValueError("app, sink and clock must be callable")
        self.app = app
        self.emit = emit
        self.clock = clock

    def _now(self):
        try:
            value = self.clock()
            if (not isinstance(value, bool) and isinstance(value, (int, float))
                    and math.isfinite(value)):
                return value
        except Exception:
            pass
        return None

    def __call__(self, environ, start_response):
        started = self._now()
        request_id = uuid.uuid4().hex
        # Internal correlation only. Overwrite any caller/server-supplied
        # value before the application can emit a related bounded event.
        environ["fuelops.request_id"] = request_id
        method = environ.get("REQUEST_METHOD")
        method = method if method in _METHODS else "OTHER"
        route = route_template(environ.get("PATH_INFO"))
        state = {"status": 500, "started": False, "failed": False}

        def capture(status, headers, exc_info=None):
            match = _STATUS.match(status) if isinstance(status, str) else None
            state["status"] = int(match.group(1)) if match else 500
            state["started"] = True
            # Do not trust or duplicate an application/client-provided ID.
            safe_headers = [
                (name, value) for name, value in headers
                if name.lower() != "x-fuelops-request-id"
            ]
            safe_headers.append(("X-FuelOps-Request-ID", request_id))
            if exc_info is None:
                return start_response(status, safe_headers)
            return start_response(status, safe_headers, exc_info)

        def finish():
            ended = self._now()
            elapsed = 0.0
            if started is not None and ended is not None:
                elapsed = round(max(0.0, (ended - started) * 1000), 3)
            status = state["status"] if state["started"] else 500
            outcome = ("error" if state["failed"] or status >= 500 else
                       "rejected" if status >= 400 else "ok")
            event = {
                "event": "http_request", "request_id": request_id,
                "method": method, "route": route, "status": status,
                "outcome": outcome, "duration_ms": elapsed,
            }
            try:
                self.emit(event)
            except Exception:
                # Telemetry is not the authorization or audit boundary.
                pass

        try:
            iterable = self.app(environ, capture)
        except BaseException:
            state["failed"] = True
            finish()
            raise
        return _ObservedIterable(iterable, state, finish)
