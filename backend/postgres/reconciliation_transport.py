"""Provider-neutral outbound transport boundary for synthetic alert evidence.

No HTTP client, endpoint, credential or provider is configured here. A trusted
provider adapter is injected and must enforce the supplied timeout and dedupe
the stable idempotency key. The caller acknowledges the outbox only after an
explicit accepted/duplicate response.
"""
import hashlib
import math
import re
import time
from collections.abc import Mapping

from postgres.reconciliation_outbox import entry_key
from postgres.reconciliation_route import ROUTES
from stock_api import ApiError

_EVENT = "fuelops_reconciliation_alert_v1"
_DESTINATION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_TRANSPORT_RESULTS = frozenset(("accepted", "duplicate"))


class RetryableAlertTransportError(Exception):
    """Explicit transient-failure signal from a trusted provider adapter.

    Only this typed signal is eligible for retry. Provider exception text is
    deliberately not retained or exposed by the transport boundary.
    """

    def __init__(self, retry_after_seconds=None):
        if (retry_after_seconds is not None and
                (isinstance(retry_after_seconds, bool)
                 or not isinstance(retry_after_seconds, (int, float))
                 or not math.isfinite(retry_after_seconds)
                 or retry_after_seconds < 0)):
            raise ValueError("retry-after must be a finite nonnegative duration")
        self.retry_after_seconds = retry_after_seconds
        super().__init__("retryable alert transport failure")


def _destinations(value):
    """Copy an exact route-to-opaque-handle map; never accept caller URLs."""
    if not isinstance(value, Mapping) or set(value) != set(ROUTES.values()):
        raise ValueError("both fixed alert destinations must be configured")
    result = {}
    for route, destination in value.items():
        if (not isinstance(route, str) or route not in ROUTES.values()
                or not isinstance(destination, str)
                or not _DESTINATION.fullmatch(destination)):
            raise ValueError("invalid alert destination handle")
        result[route] = destination
    if len(set(result.values())) != len(result):
        raise ValueError("alert destinations must be distinct")
    return result


def _idempotency_key(entry, route):
    """Return a stable opaque key for one canonical outcome/window claim."""
    outcome, window_seconds, window_start, count = entry_key(entry)
    material = "\0".join((
        _EVENT, route, outcome, str(window_seconds),
        entry["window_start"], str(count),
    ))
    digest = hashlib.sha256(material.encode("ascii")).hexdigest()
    return "fuelops-alert-v1-" + digest


def _payload(entry):
    """Build the fixed, minimal envelope; never forward arbitrary entry data."""
    return {
        "event": _EVENT,
        "outcome": entry["outcome"],
        "count": entry["count"],
        "window_seconds": entry["window_seconds"],
        "window_start": entry["window_start"],
    }


class ReconciliationAlertTransport:
    """Send routed alert evidence through an injected idempotent provider.

    The route sink first persists the fixed route fact. Each provider attempt
    receives an opaque configured destination handle, stable idempotency key,
    allowlisted payload and remaining timeout. It must return exactly
    "accepted" or "duplicate", or raise RetryableAlertTransportError only
    when a failure is known to be transient. Unknown failures are not retried.

    This adapter is synchronous and cannot forcibly interrupt a misbehaving
    provider callable. The provider implementation must enforce timeout and
    idempotency. Bounded retries reuse the same key; a timeout after remote
    acceptance leaves the outbox pending for a later explicit run.
    """

    def __init__(self, route_sink, transport, destinations, *, timeout=2.0,
                 max_attempts=3, backoff_base_seconds=0.05,
                 max_retry_delay_seconds=0.5, sleep=time.sleep):
        if not callable(getattr(route_sink, "deliver", None)) or not callable(transport):
            raise ValueError("route sink and transport callable are required")
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= 10):
            raise ValueError("transport timeout must be finite and between 0 and 10 seconds")
        if (isinstance(max_attempts, bool) or not isinstance(max_attempts, int)
                or not 1 <= max_attempts <= 5):
            raise ValueError("transport attempts must be an integer from 1 to 5")
        if (isinstance(backoff_base_seconds, bool)
                or not isinstance(backoff_base_seconds, (int, float))
                or not math.isfinite(backoff_base_seconds)
                or not 0 < backoff_base_seconds <= 1):
            raise ValueError("retry backoff base must be finite and between 0 and 1 second")
        if (isinstance(max_retry_delay_seconds, bool)
                or not isinstance(max_retry_delay_seconds, (int, float))
                or not math.isfinite(max_retry_delay_seconds)
                or not backoff_base_seconds <= max_retry_delay_seconds <= 2):
            raise ValueError("maximum retry delay must be between the base and 2 seconds")
        if not callable(sleep):
            raise ValueError("retry sleep function is required")
        self.route_sink = route_sink
        self.transport = transport
        self.destinations = _destinations(destinations)
        self.timeout = float(timeout)
        self.max_attempts = max_attempts
        self.backoff_base_seconds = float(backoff_base_seconds)
        self.max_retry_delay_seconds = float(max_retry_delay_seconds)
        self.sleep = sleep

    def deliver(self, entry, *, deadline):
        """Persist route, retry classified transient failures, and return status."""
        entry_key(entry)
        route = ROUTES[entry["outcome"]]
        destination = self.destinations[route]
        key = _idempotency_key(entry, route)
        payload = _payload(entry)

        deadline.remaining()
        routed = self.route_sink.deliver(dict(entry), deadline=deadline)
        if type(routed) is not bool:
            raise ValueError("invalid reconciliation route confirmation")

        for attempt in range(self.max_attempts):
            timeout = min(self.timeout, deadline.remaining())
            try:
                result = self.transport(
                    destination=destination,
                    idempotency_key=key,
                    payload=dict(payload),
                    timeout_seconds=timeout,
                )
            except RetryableAlertTransportError as exc:
                # Retry only an explicit provider classification. Every
                # attempt reuses the same idempotency key and bounded payload.
                if attempt + 1 >= self.max_attempts:
                    raise ApiError(503, "alert_transport_unavailable") from None
                delay = self.backoff_base_seconds * (2 ** attempt)
                if exc.retry_after_seconds is not None:
                    delay = max(delay, exc.retry_after_seconds)
                if delay > self.max_retry_delay_seconds:
                    # The durable queue cannot safely preserve an unknown
                    # provider Retry-After beyond this adapter's cap.
                    raise ApiError(503, "alert_rate_limited") from None
                if delay >= deadline.remaining():
                    raise ApiError(503, "alert_transport_unavailable") from None
                try:
                    self.sleep(delay)
                except Exception:
                    raise ApiError(503, "alert_transport_unavailable") from None
                deadline.remaining()
                continue
            except Exception:
                # Unknown failures are terminal for the durable retry queue.
                # Never expose addresses, response bodies or credentials.
                raise ApiError(503, "alert_transport_failed") from None
            break

        if not isinstance(result, str) or result not in _TRANSPORT_RESULTS:
            raise ApiError(503, "alert_transport_unconfirmed")

        # If the provider accepted just before the local deadline expired, do
        # not append an outbox receipt. A retry carries the same dedupe key.
        deadline.remaining()
        return result == "accepted"
