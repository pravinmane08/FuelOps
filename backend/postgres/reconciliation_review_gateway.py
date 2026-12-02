"""Opt-in synthetic global alert-review gateway for a trusted reviewer.

This is not a production operator workflow or a tenant-scoped alert API. The
underlying queue deliberately contains no tenant/station identity. Only an
explicitly configured, verified synthetic supervisor identity may access the
global queue; ordinary station supervisors must not be treated as global
reviewers. The marker is not proof of human review or external delivery.
"""
import re
import time
from urllib.parse import parse_qsl

from identity_adapter import VerifiedIdentityMiddleware
from postgres.reconciliation_review import (
    SyntheticReconciliationAlertReview, _review_entry,
)
from postgres.request_deadline import RequestDeadline
from request_telemetry import RequestTelemetry
from stock_api import ApiError, IDENTIFIER, Principal, json_response, read_payload

PATH = "/v1/reconciliation/alerts/review"
_QUEUE_EVENT = "correction_reconciliation_alert_review_queue"
_REVIEW_EVENT = "correction_reconciliation_alert_review"
_LIMIT = re.compile(r"^[1-9][0-9]{0,2}$")
_STATUSES = {
    400: "400 Bad Request", 401: "401 Unauthorized", 403: "403 Forbidden",
    404: "404 Not Found", 405: "405 Method Not Allowed",
    409: "409 Conflict", 415: "415 Unsupported Media Type",
    503: "503 Service Unavailable",
}


def _configured_identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError("reviewer tenant and actor must be configured identifiers")
    return value


def _authorize_reviewer(principal, tenant, actor):
    # The queue is global, not station-scoped. A supervisor role alone is
    # insufficient: the trusted deployment/test configuration must name the
    # exact verified synthetic reviewer. No request field selects that policy.
    if not isinstance(principal, Principal):
        raise ApiError(401, "authentication_required")
    if (not isinstance(principal.tenant, str) or
            not isinstance(principal.actor, str) or
            not IDENTIFIER.fullmatch(principal.tenant) or
            not IDENTIFIER.fullmatch(principal.actor)):
        raise ApiError(401, "invalid_principal")
    if (principal.role != "supervisor" or
            (principal.tenant, principal.actor) != (tenant, actor)):
        raise ApiError(403, "reviewer_forbidden")


def _limit(query):
    if not isinstance(query, str) or len(query) > 1024:
        raise ApiError(400, "invalid_query")
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True,
                          max_num_fields=2)
    except ValueError:
        raise ApiError(400, "invalid_query") from None
    if not pairs:
        return 20
    if len(pairs) != 1 or pairs[0][0] != "limit":
        raise ApiError(400, "invalid_query")
    value = pairs[0][1]
    if not _LIMIT.fullmatch(value) or int(value) > 100:
        raise ApiError(400, "invalid_query")
    return int(value)


def application(connection_scope, verifier, issuer, audience, emit, *,
                reviewer_tenant, reviewer_actor, request_timeout=10,
                identity_clock=time.time, telemetry_clock=time.monotonic,
                deadline_clock=time.monotonic):
    """Compose an explicit global synthetic review queue with verified identity.

    GET returns a bounded, non-reserving pending page. POST accepts only the
    canonical routed entry and appends an idempotent marker. Authorization and
    input validation happen before a trusted connection is acquired. No
    tenant/station/actor or route is selected by the caller; no correction
    command, scheduler, external paging or production access policy is added.
    """
    reviewer_tenant = _configured_identifier(reviewer_tenant)
    reviewer_actor = _configured_identifier(reviewer_actor)
    review = SyntheticReconciliationAlertReview(connection_scope)
    RequestDeadline(request_timeout, clock=deadline_clock)

    def dispatch(environ, start_response):
        try:
            if environ.get("PATH_INFO") != PATH:
                raise ApiError(404, "not_found")
            method = environ.get("REQUEST_METHOD", "")
            if method not in ("GET", "POST"):
                raise ApiError(405, "method_not_allowed")
            _authorize_reviewer(environ.get("fuelops.principal"),
                                reviewer_tenant, reviewer_actor)
            if method == "GET":
                limit = _limit(environ.get("QUERY_STRING", ""))
                deadline = RequestDeadline(request_timeout, clock=deadline_clock)
                entries = review.pending(deadline=deadline, limit=limit)
                return json_response(start_response, "200 OK", {
                    "event": _QUEUE_EVENT, "items": entries,
                })

            if environ.get("QUERY_STRING", ""):
                raise ApiError(400, "invalid_query")
            entry = read_payload(environ)
            try:
                _review_entry(entry)
            except ValueError:
                raise ApiError(400, "invalid_review_entry") from None
            deadline = RequestDeadline(request_timeout, clock=deadline_clock)
            principal = environ.get("fuelops.principal")
            try:
                created = review.review(
                    entry, deadline=deadline,
                    reviewer_tenant=principal.tenant,
                    reviewer_actor=principal.actor,
                )
            except ValueError:
                # Unknown/mismatched canonical keys and invalid database
                # results fail closed without exposing driver or key detail.
                raise ApiError(409, "review_entry_conflict") from None
            return json_response(start_response,
                                 "201 Created" if created else "200 OK", {
                                     "event": _REVIEW_EVENT, "recorded": created,
                                 })
        except ApiError as exc:
            return json_response(start_response, _STATUSES.get(
                exc.status, "503 Service Unavailable"), {"error": exc.code})

    identity = VerifiedIdentityMiddleware(
        dispatch, verifier, issuer, audience, clock=identity_clock,
    )
    return RequestTelemetry(identity, emit, clock=telemetry_clock)
