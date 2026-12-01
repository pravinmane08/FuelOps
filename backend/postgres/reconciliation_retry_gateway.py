"""Verified synthetic gateway for dead-letter inspection and requeue.

This is an opt-in reference boundary, not a production operator console. The
queue is global, so access is restricted to one explicitly configured,
verified supervisor principal. Reviewer identity is taken only from verified
middleware state; request bodies and headers cannot choose the auditor.
"""
from datetime import datetime, timezone
import re
import time
from urllib.parse import parse_qsl

from identity_adapter import VerifiedIdentityMiddleware
from postgres.reconciliation_outbox import entry_key
from postgres.reconciliation_alert_history import (
    InvalidAuditCursor, SyntheticReconciliationAlertHistory,
)
from postgres.reconciliation_retry import SyntheticReconciliationAlertRetryQueue
from postgres.request_deadline import RequestDeadline
from request_telemetry import RequestTelemetry
from stock_api import ApiError, IDENTIFIER, Principal, json_response, read_payload

PATH = "/v1/reconciliation/alerts/dead-letters"
REQUEUE_PATH = PATH + "/requeue"
HISTORY_PATH = PATH + "/history"
_QUEUE_EVENT = "correction_reconciliation_alert_dead_letters"
_REQUEUE_EVENT = "correction_reconciliation_alert_requeue"
_HISTORY_EVENT = "correction_reconciliation_alert_history"
_REQUEUE_REASONS = frozenset({
    "provider_configuration_fixed",
    "operator_reviewed",
    "false_positive_rechecked",
})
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
    # The retry queue has no tenant/station partition. A supervisor role alone
    # is insufficient: the exact global reviewer must be configured out of band.
    if not isinstance(principal, Principal):
        raise ApiError(401, "authentication_required")
    if (not isinstance(principal.tenant, str)
            or not isinstance(principal.actor, str)
            or not IDENTIFIER.fullmatch(principal.tenant)
            or not IDENTIFIER.fullmatch(principal.actor)):
        raise ApiError(401, "invalid_principal")
    if (principal.role != "supervisor"
            or (principal.tenant, principal.actor) != (tenant, actor)):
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



def _history_query(query):
    if not isinstance(query, str) or len(query) > 1024:
        raise ApiError(400, "invalid_query")
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True,
                          max_num_fields=2)
    except ValueError:
        raise ApiError(400, "invalid_query") from None
    values = {}
    for key, value in pairs:
        if key not in ("limit", "cursor") or key in values:
            raise ApiError(400, "invalid_query")
        values[key] = value
    limit_text = values.get("limit", "20")
    if not _LIMIT.fullmatch(limit_text) or int(limit_text) > 100:
        raise ApiError(400, "invalid_query")
    cursor = values.get("cursor")
    if cursor is not None and len(cursor) > 512:
        raise ApiError(400, "invalid_history_cursor")
    return int(limit_text), cursor


def _serialize_dead_letter(item):
    timestamp = item.get("dead_lettered_at")
    if not isinstance(timestamp, datetime) or timestamp.tzinfo is None:
        raise ValueError("invalid reconciliation dead-letter timestamp")
    timestamp = timestamp.astimezone(timezone.utc)
    return {
        "entry": item["entry"],
        "generation": item["generation"],
        "attempt_count": item["attempt_count"],
        "failure_code": item["failure_code"],
        "dead_lettered_at": timestamp.isoformat(timespec="microseconds").replace(
            "+00:00", "Z",
        ),
    }


def application(connection_scope, verifier, issuer, audience, emit, *,
                reviewer_tenant, reviewer_actor, request_timeout=10,
                identity_clock=time.time, telemetry_clock=time.monotonic,
                deadline_clock=time.monotonic):
    """Compose verified identity, bounded dead-letter routes and safe telemetry.

    GET returns at most 100 unresolved dead letters. POST requeues one canonical
    entry with a fixed reason code. The caller cannot supply reviewer identity,
    tenant, station, route, SQL scope, provider or destination. The injected
    connection scope must use a trusted fixed schema and release each lease.
    """
    if not callable(connection_scope):
        raise ValueError("connection scope must be callable")
    reviewer_tenant = _configured_identifier(reviewer_tenant)
    reviewer_actor = _configured_identifier(reviewer_actor)
    RequestDeadline(request_timeout, clock=deadline_clock)

    def dispatch(environ, start_response):
        try:
            path = environ.get("PATH_INFO")
            method = environ.get("REQUEST_METHOD", "")
            if path == PATH:
                if method != "GET":
                    raise ApiError(405, "method_not_allowed")
            elif path == HISTORY_PATH:
                if method != "GET":
                    raise ApiError(405, "method_not_allowed")
            elif path == REQUEUE_PATH:
                if method != "POST":
                    raise ApiError(405, "method_not_allowed")
            else:
                raise ApiError(404, "not_found")

            principal = environ.get("fuelops.principal")
            _authorize_reviewer(principal, reviewer_tenant, reviewer_actor)

            if path == HISTORY_PATH:
                limit, cursor = _history_query(environ.get("QUERY_STRING", ""))
                deadline = RequestDeadline(request_timeout, clock=deadline_clock)
                history = SyntheticReconciliationAlertHistory(connection_scope)
                try:
                    page = history.page(
                        deadline=deadline, limit=limit, cursor=cursor,
                    )
                except InvalidAuditCursor:
                    raise ApiError(400, "invalid_history_cursor") from None
                except ApiError:
                    raise
                except Exception:
                    raise ApiError(503, "reconciliation_retry_unavailable") from None
                return json_response(start_response, "200 OK", {
                    "event": _HISTORY_EVENT, **page,
                })

            if path == PATH:
                limit = _limit(environ.get("QUERY_STRING", ""))
                deadline = RequestDeadline(request_timeout, clock=deadline_clock)
                queue = SyntheticReconciliationAlertRetryQueue(connection_scope)
                try:
                    items = [
                        _serialize_dead_letter(item)
                        for item in queue.dead_letters(deadline=deadline, limit=limit)
                    ]
                except ApiError:
                    raise
                except Exception:
                    raise ApiError(503, "reconciliation_retry_unavailable") from None
                return json_response(start_response, "200 OK", {
                    "event": _QUEUE_EVENT, "items": items,
                })

            if environ.get("QUERY_STRING", ""):
                raise ApiError(400, "invalid_query")
            payload = read_payload(environ)
            if not isinstance(payload, dict) or set(payload) != {
                    "entry", "generation", "reason_code"}:
                raise ApiError(400, "invalid_requeue_payload")
            entry = payload["entry"]
            try:
                entry_key(entry)
            except (TypeError, ValueError):
                raise ApiError(400, "invalid_dead_letter_entry") from None
            generation = payload["generation"]
            reason_code = payload["reason_code"]
            if (type(generation) is not int or generation < 1
                    or not isinstance(reason_code, str)
                    or reason_code not in _REQUEUE_REASONS):
                raise ApiError(400, "invalid_dead_letter_requeue")

            # The queue's callback receives this exact Principal object. It
            # cannot authorize a caller-provided reviewer dictionary or header.
            def authorize(candidate, _entry, _reason):
                if (candidate is not principal
                        or principal.role != "supervisor"
                        or (principal.tenant, principal.actor) != (
                            reviewer_tenant, reviewer_actor)):
                    return None
                return {"tenant": principal.tenant, "actor": principal.actor}

            deadline = RequestDeadline(request_timeout, clock=deadline_clock)
            queue = SyntheticReconciliationAlertRetryQueue(
                connection_scope, authorize_requeue=authorize,
            )
            try:
                requeued = queue.requeue_dead_letter(
                    entry, generation=generation, reason_code=reason_code,
                    reviewer=principal, deadline=deadline,
                )
            except ApiError:
                raise
            except PermissionError:
                raise ApiError(403, "reviewer_forbidden") from None
            except ValueError:
                raise ApiError(409, "dead_letter_requeue_conflict") from None
            except Exception:
                raise ApiError(503, "reconciliation_retry_unavailable") from None
            if not requeued:
                raise ApiError(409, "dead_letter_requeue_conflict")
            return json_response(start_response, "202 Accepted", {
                "event": _REQUEUE_EVENT, "queued": True,
                "generation": generation + 1,
            })
        except ApiError as exc:
            return json_response(start_response, _STATUSES.get(
                exc.status, "503 Service Unavailable"), {"error": exc.code})

    identity = VerifiedIdentityMiddleware(
        dispatch, verifier, issuer, audience, clock=identity_clock,
    )
    return RequestTelemetry(identity, emit, clock=telemetry_clock)
