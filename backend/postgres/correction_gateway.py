"""Synthetic verified PostgreSQL correction composition boundary.

This is not a production gateway or connection pool. The injected scope must
lease one idle, READ COMMITTED connection with a trusted fixed search_path and
release it on exit. It must never select a database from request input.
"""
import time

from identity_adapter import VerifiedIdentityMiddleware
from postgres import correction_api
from postgres.request_deadline import RequestDeadline
from request_telemetry import RequestTelemetry
from stock_api import ApiError, authorize, identifier


def application(connection_scope, verifier, issuer, audience, emit, *,
                identity_clock=time.time, telemetry_clock=time.monotonic,
                request_timeout=10, deadline_clock=time.monotonic):
    """Compose secret-safe telemetry, verified identity and correction routes.

    connection_scope is a trusted, injected context-manager factory. It is
    called only after route/method and verified-principal authorization checks.
    The correction adapter returns a bounded JSON response; consume and close
    it inside the lease so no response can use a released connection. This
    boundary deliberately does not support arbitrary streaming applications.
    """
    if not callable(connection_scope):
        raise ValueError("connection scope must be callable")
    RequestDeadline(request_timeout, clock=deadline_clock)

    def dispatch(environ, start_response):
        try:
            station, _action, shift_id, permission = correction_api.route_request(environ)
            authorize(environ.get("fuelops.principal"), station, permission)
            if shift_id is not None:
                identifier(shift_id, "shift_id")
        except ApiError as exc:
            return correction_api.error_response(start_response, exc)

        # The same monotonic budget follows acquisition, retries and SQL.
        # Never infer tenant, station, schema or DSN from request data.
        deadline = RequestDeadline(request_timeout, clock=deadline_clock)
        try:
            with connection_scope(deadline=deadline) as connection:
                deadline.remaining()
                iterable = correction_api.application(
                    connection, deadline=deadline,
                )(environ, start_response)
                try:
                    return list(iterable)
                finally:
                    close = getattr(iterable, "close", None)
                    if close is not None:
                        close()
        except ApiError as exc:
            # A bounded provider may reject acquisition before a response has
            # started. Never expose connection or pool implementation details.
            return correction_api.error_response(start_response, exc)

    identity = VerifiedIdentityMiddleware(
        dispatch, verifier, issuer, audience, clock=identity_clock,
    )
    return RequestTelemetry(identity, emit, clock=telemetry_clock)
