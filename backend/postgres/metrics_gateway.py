"""Authenticated, bounded Prometheus endpoint for synthetic process metrics.

This WSGI composition is opt-in. It opens no listener and does not configure
a production scrape target, identity provider or network boundary.
"""
import time

from identity_adapter import VerifiedIdentityMiddleware
from postgres.metrics_exposition import (
    render_prometheus_metrics,
    render_prometheus_pool_metrics,
)
from request_telemetry import RequestTelemetry
from stock_api import ApiError, IDENTIFIER, Principal, json_response

PATH = "/v1/operations/metrics"
_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
_MAX_RESPONSE_BYTES = 16 * 1024
_STATUSES = {
    400: "400 Bad Request",
    401: "401 Unauthorized",
    403: "403 Forbidden",
    404: "404 Not Found",
    405: "405 Method Not Allowed",
    503: "503 Service Unavailable",
}


def _configured_identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError("metrics reader identity must be a configured identifier")
    return value


def _authorize_metrics_reader(principal, tenant, actor):
    # Metrics are process-wide, not station-scoped. Require one exact
    # out-of-band supervisor identity rather than trusting a role alone.
    if not isinstance(principal, Principal):
        raise ApiError(401, "authentication_required")
    if (not isinstance(principal.tenant, str)
            or not isinstance(principal.actor, str)
            or not IDENTIFIER.fullmatch(principal.tenant)
            or not IDENTIFIER.fullmatch(principal.actor)):
        raise ApiError(401, "invalid_principal")
    if (principal.role != "supervisor"
            or (principal.tenant, principal.actor) != (tenant, actor)):
        raise ApiError(403, "metrics_forbidden")


def application(pool, reconciliation_monitor, verifier, issuer, audience, emit,
                *, reader_tenant, reader_actor, aggregate_pool_metrics=None,
                identity_clock=time.time, telemetry_clock=time.monotonic):
    """Build the complete verified-identity and secret-safe telemetry WSGI app.

    The pool and monitor are injected process-local objects. Authentication is
    performed before either snapshot method is called. Only the exact
    configured global supervisor may read this process-wide metrics surface.
    """
    pool_snapshot = getattr(pool, "metrics_snapshot", None)
    monitor_snapshot = getattr(reconciliation_monitor, "metrics_snapshot", None)
    if not callable(monitor_snapshot):
        raise ValueError("reconciliation metrics snapshot provider is required")
    if aggregate_pool_metrics is None:
        if not callable(pool_snapshot):
            raise ValueError("pool metrics snapshot provider is required")
    elif not callable(aggregate_pool_metrics):
        raise ValueError("aggregate pool metrics provider must be callable")
    if not callable(verifier) or not callable(emit):
        raise ValueError("verifier and telemetry sink are required")
    reader_tenant = _configured_identifier(reader_tenant)
    reader_actor = _configured_identifier(reader_actor)

    def dispatch(environ, start_response):
        try:
            if environ.get("PATH_INFO") != PATH:
                raise ApiError(404, "not_found")
            if environ.get("REQUEST_METHOD") != "GET":
                raise ApiError(405, "method_not_allowed")
            if environ.get("QUERY_STRING", "") != "":
                raise ApiError(400, "invalid_query")

            principal = environ.get("fuelops.principal")
            _authorize_metrics_reader(principal, reader_tenant, reader_actor)

            try:
                if aggregate_pool_metrics is None:
                    current_pool_snapshot = pool_snapshot()
                    worker_count = None
                    max_pool_size = 32
                else:
                    aggregate = aggregate_pool_metrics()
                    if (type(aggregate) is not dict
                            or set(aggregate) != {"pool_snapshot", "worker_count"}):
                        raise ValueError("invalid aggregated pool metrics")
                    current_pool_snapshot = aggregate["pool_snapshot"]
                    worker_count = aggregate["worker_count"]
                    max_pool_size = 4096
                # Validate the shared/local pool payload before reading the
                # process-local reconciliation monitor snapshot.
                render_prometheus_pool_metrics(
                    current_pool_snapshot,
                    worker_count=worker_count,
                    max_pool_size=max_pool_size,
                )
                current_monitor_snapshot = monitor_snapshot()
                rendered = render_prometheus_metrics(
                    current_pool_snapshot, current_monitor_snapshot,
                    worker_count=worker_count, max_pool_size=max_pool_size,
                )
                body = rendered.encode("utf-8")
                if len(body) > _MAX_RESPONSE_BYTES:
                    raise ValueError("metrics response exceeds fixed limit")
            except Exception:
                # Do not expose snapshot, formatter or provider exception text.
                raise ApiError(503, "metrics_unavailable") from None

            start_response("200 OK", [
                ("Content-Type", _CONTENT_TYPE),
                ("Content-Length", str(len(body))),
                ("Cache-Control", "no-store"),
                ("X-Content-Type-Options", "nosniff"),
            ])
            return [body]
        except ApiError as exc:
            return json_response(
                start_response,
                _STATUSES.get(exc.status, "503 Service Unavailable"),
                {"error": exc.code},
            )

    identity = VerifiedIdentityMiddleware(
        dispatch, verifier, issuer, audience, clock=identity_clock,
    )
    return RequestTelemetry(identity, emit, clock=telemetry_clock)
