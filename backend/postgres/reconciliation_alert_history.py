"""Read-only, bounded history for synthetic reconciliation alert retries.

This exposes append-only dead-letter and requeue facts to the explicitly
configured global reviewer. It is not a production audit-retention service.
"""
import base64
import binascii
from datetime import datetime, timezone
import re

from postgres.reconciliation_outbox import _entry
from postgres.transaction_retry import run_read_transaction

_EVENT_TYPES = frozenset(("dead_letter", "requeue"))
_FAILURE_CODES = frozenset((
    "alert_transport_unavailable",
    "alert_transport_unconfirmed",
    "alert_transport_failed",
    "alert_rate_limited",
    "request_deadline_exceeded",
    "commit_outcome_unknown",
    "unclassified_failure",
    "worker_lease_expired",
))
_REQUEUE_REASONS = frozenset((
    "provider_configuration_fixed",
    "operator_reviewed",
    "false_positive_rechecked",
))
_REVIEWER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_CURSOR = re.compile(r"^[A-Za-z0-9_-]{1,512}$")

HISTORY_SQL = """
    WITH events AS (
        SELECT 'dead_letter'::text AS event_type, d.id,
               d.dead_lettered_at AS occurred_at,
               d.outcome, d.window_seconds, d.window_start, c.threshold,
               d.generation, d.attempt_count, d.failure_code,
               NULL::text AS reason_code, NULL::text AS reviewer_tenant,
               NULL::text AS reviewer_actor
          FROM fuelops_correction_reconciliation_alert_dead_letter AS d
          JOIN fuelops_correction_reconciliation_alert_claim AS c
            USING (outcome, window_seconds, window_start)
        UNION ALL
        SELECT 'requeue'::text AS event_type, q.id,
               q.requeued_at AS occurred_at,
               q.outcome, q.window_seconds, q.window_start, c.threshold,
               q.generation, NULL::integer AS attempt_count,
               NULL::text AS failure_code, q.reason_code,
               q.reviewer_tenant, q.reviewer_actor
          FROM fuelops_correction_reconciliation_alert_requeue AS q
          JOIN fuelops_correction_reconciliation_alert_claim AS c
            USING (outcome, window_seconds, window_start)
    )
    SELECT event_type, id, occurred_at, outcome, window_seconds,
           window_start, threshold, generation, attempt_count, failure_code,
           reason_code, reviewer_tenant, reviewer_actor
      FROM events
     WHERE (%s::timestamptz IS NULL
            OR occurred_at < %s::timestamptz
            OR (occurred_at = %s::timestamptz AND event_type > %s::text)
            OR (occurred_at = %s::timestamptz AND event_type = %s::text
                AND id < %s::bigint))
     ORDER BY occurred_at DESC, event_type ASC, id DESC
     LIMIT %s
"""


class InvalidAuditCursor(ValueError):
    """The caller supplied a malformed or non-canonical history cursor."""


def _timestamp_text(value):
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("invalid reconciliation alert history timestamp")
    return value.astimezone(timezone.utc).isoformat(
        timespec="microseconds",
    ).replace("+00:00", "Z")


def encode_cursor(occurred_at, event_type, event_id):
    """Encode the last returned sort key as an opaque URL-safe cursor."""
    if event_type not in _EVENT_TYPES or type(event_id) is not int or event_id < 1:
        raise ValueError("invalid reconciliation alert history cursor")
    raw = "\n".join((_timestamp_text(occurred_at), event_type, str(event_id)))
    return base64.urlsafe_b64encode(raw.encode("ascii")).decode("ascii").rstrip("=")


def decode_cursor(value):
    """Return (UTC timestamp, event type, ID), rejecting non-canonical input."""
    if value is None:
        return None
    if not isinstance(value, str) or not _CURSOR.fullmatch(value):
        raise InvalidAuditCursor("invalid reconciliation alert history cursor")
    try:
        padded = value + "=" * (-len(value) % 4)
        raw = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
        parts = raw.decode("ascii").split("\n")
        if len(parts) != 3:
            raise ValueError()
        timestamp_text, event_type, event_id_text = parts
        if event_type not in _EVENT_TYPES:
            raise ValueError()
        if not re.fullmatch(r"[1-9][0-9]{0,18}", event_id_text):
            raise ValueError()
        event_id = int(event_id_text)
        occurred_at = datetime.fromisoformat(
            timestamp_text[:-1] + "+00:00"
            if timestamp_text.endswith("Z") else timestamp_text
        )
        if _timestamp_text(occurred_at) != timestamp_text:
            raise ValueError()
        return occurred_at.astimezone(timezone.utc), event_type, event_id
    except (ValueError, UnicodeDecodeError, binascii.Error, OverflowError):
        raise InvalidAuditCursor(
            "invalid reconciliation alert history cursor",
        ) from None


class SyntheticReconciliationAlertHistory:
    """Read append-only dead-letter and requeue events with keyset pagination."""

    def __init__(self, connection_scope):
        if not callable(connection_scope):
            raise ValueError("connection scope must be callable")
        self.connection_scope = connection_scope

    @staticmethod
    def _event(row):
        if not isinstance(row, (tuple, list)) or len(row) != 13:
            raise ValueError("invalid reconciliation alert history row")
        (event_type, event_id, occurred_at, outcome, window_seconds,
         window_start, threshold, generation, attempt_count, failure_code,
         reason_code, reviewer_tenant, reviewer_actor) = row
        if (event_type not in _EVENT_TYPES or type(event_id) is not int
                or event_id < 1 or type(generation) is not int
                or not 1 <= generation <= 1_000_000):
            raise ValueError("invalid reconciliation alert history row")
        entry = _entry(outcome, window_seconds, window_start, threshold)
        timestamp = _timestamp_text(occurred_at)

        reviewer = None
        if event_type == "dead_letter":
            if (type(attempt_count) is not int or not 1 <= attempt_count <= 5
                    or failure_code not in _FAILURE_CODES
                    or reason_code is not None
                    or reviewer_tenant is not None or reviewer_actor is not None):
                raise ValueError("invalid reconciliation dead-letter history row")
        else:
            if (attempt_count is not None or failure_code is not None
                    or reason_code not in _REQUEUE_REASONS):
                raise ValueError("invalid reconciliation requeue history row")
            if (reviewer_tenant is None) != (reviewer_actor is None):
                raise ValueError("invalid reconciliation requeue reviewer")
            if reviewer_tenant is not None:
                if (not isinstance(reviewer_tenant, str)
                        or not _REVIEWER_ID.fullmatch(reviewer_tenant)
                        or not isinstance(reviewer_actor, str)
                        or not _REVIEWER_ID.fullmatch(reviewer_actor)):
                    raise ValueError("invalid reconciliation requeue reviewer")
                reviewer = {"tenant": reviewer_tenant, "actor": reviewer_actor}

        return {
            "id": event_id,
            "type": event_type,
            "occurred_at": timestamp,
            "entry": entry,
            "generation": generation,
            "attempt_count": attempt_count,
            "failure_code": failure_code,
            "reason_code": reason_code,
            "reviewer": reviewer,
        }

    def page(self, *, deadline, limit=20, cursor=None):
        """Return at most 100 events, newest first, with a stable next cursor."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("history limit must be between 1 and 100")
        decoded = decode_cursor(cursor)
        deadline.remaining()
        if decoded is None:
            timestamp = event_type = event_id = None
        else:
            timestamp, event_type, event_id = decoded
        params = (
            timestamp, timestamp, timestamp, event_type,
            timestamp, event_type, event_id, limit + 1,
        )
        with self.connection_scope(deadline=deadline) as connection:
            def read():
                rows = connection.execute(HISTORY_SQL, params).fetchall()
                if not isinstance(rows, list) or len(rows) > limit + 1:
                    raise ValueError("invalid reconciliation alert history result")
                has_more = len(rows) > limit
                selected = rows[:limit]
                items = [self._event(row) for row in selected]
                next_cursor = None
                if has_more and selected:
                    last = selected[-1]
                    next_cursor = encode_cursor(last[2], last[0], last[1])
                return {"items": items, "next_cursor": next_cursor}

            return run_read_transaction(connection, read, deadline=deadline)
