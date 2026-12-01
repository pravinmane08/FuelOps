"""Provider-neutral outbound transport boundary for synthetic alert evidence.

No HTTP client, endpoint, credential or provider is configured here. A trusted
provider adapter is injected and must enforce the supplied timeout and dedupe
the stable idempotency key. The caller acknowledges the outbox only after an
explicit accepted/duplicate response.
"""
import hashlib
import math
import re
from collections.abc import Mapping

from postgres.reconciliation_outbox import entry_key
from postgres.reconciliation_route import ROUTES
from stock_api import ApiError

_EVENT = "fuelops_reconciliation_alert_v1"
_DESTINATION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_TRANSPORT_RESULTS = frozenset(("accepted", "duplicate"))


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

    The route sink first persists the fixed route fact. The injected transport
    then receives an opaque configured destination handle, stable idempotency
    key, allowlisted payload and remaining timeout. It must return exactly
    "accepted" for a new acceptance or "duplicate" when that same key was
    already accepted. Failures must raise or return any other value.

    This adapter is synchronous and cannot forcibly interrupt a misbehaving
    provider callable. The provider implementation must enforce timeout and
    idempotency. A timeout after remote acceptance leaves the outbox pending;
    a later explicit run safely retries with the same key.
    """

    def __init__(self, route_sink, transport, destinations, *, timeout=2.0):
        if not callable(getattr(route_sink, "deliver", None)) or not callable(transport):
            raise ValueError("route sink and transport callable are required")
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or not 0 < timeout <= 10):
            raise ValueError("transport timeout must be finite and between 0 and 10 seconds")
        self.route_sink = route_sink
        self.transport = transport
        self.destinations = _destinations(destinations)
        self.timeout = float(timeout)

    def deliver(self, entry, *, deadline):
        """Persist route, call provider once, and return new/duplicate status."""
        entry_key(entry)
        route = ROUTES[entry["outcome"]]
        destination = self.destinations[route]
        key = _idempotency_key(entry, route)
        payload = _payload(entry)

        deadline.remaining()
        routed = self.route_sink.deliver(dict(entry), deadline=deadline)
        if type(routed) is not bool:
            raise ValueError("invalid reconciliation route confirmation")

        remaining = deadline.remaining()
        timeout = min(self.timeout, remaining)
        try:
            result = self.transport(
                destination=destination,
                idempotency_key=key,
                payload=dict(payload),
                timeout_seconds=timeout,
            )
        except Exception:
            # Provider details can contain addresses, response bodies or
            # credentials. Keep the public failure deliberately generic.
            raise ApiError(503, "alert_transport_unavailable") from None

        if not isinstance(result, str) or result not in _TRANSPORT_RESULTS:
            raise ApiError(503, "alert_transport_unconfirmed")

        # If the provider accepted just before the local deadline expired, do
        # not append an outbox receipt. A retry carries the same dedupe key.
        deadline.remaining()
        return result == "accepted"
