"""Synthetic durable handoff for committed reconciliation alert claims.

The outbox is not an external delivery service or a production audit policy.
A consumer may read pending entries more than once and acknowledge only after
its own synthetic sink confirms receipt. The composite key is the consumer's
idempotency key; no request identity or caller-selected destination is used.
"""
from datetime import datetime, timezone
import re
import uuid

from postgres.transaction_retry import run_command_transaction, run_read_transaction

_ALERTABLE = ("conflict", "not_observed", "unavailable", "non_fresh")
_EVENT = "correction_reconciliation_alert_outbox"
_FIELDS = {"event", "outcome", "count", "window_seconds", "window_start"}
_UTC_SECOND = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

PENDING_SQL = """
    SELECT o.outcome, o.window_seconds, o.window_start, c.threshold
      FROM fuelops_correction_reconciliation_alert_outbox AS o
      JOIN fuelops_correction_reconciliation_alert_claim AS c
        USING (outcome, window_seconds, window_start)
      LEFT JOIN fuelops_correction_reconciliation_alert_receipt AS r
        USING (outcome, window_seconds, window_start)
     WHERE r.outcome IS NULL
     ORDER BY o.window_start, o.window_seconds, o.outcome
     LIMIT %s
"""
ACK_SQL = """
    INSERT INTO fuelops_correction_reconciliation_alert_receipt
        (outcome, window_seconds, window_start)
    SELECT o.outcome, o.window_seconds, o.window_start
      FROM fuelops_correction_reconciliation_alert_outbox AS o
      JOIN fuelops_correction_reconciliation_alert_claim AS c
        USING (outcome, window_seconds, window_start)
     WHERE o.outcome = %s AND o.window_seconds = %s AND o.window_start = %s
       AND c.threshold = %s
    ON CONFLICT (outcome, window_seconds, window_start) DO NOTHING
    RETURNING outcome
"""
ACK_EXISTS_SQL = """
    SELECT 1
      FROM fuelops_correction_reconciliation_alert_receipt AS r
      JOIN fuelops_correction_reconciliation_alert_claim AS c
        USING (outcome, window_seconds, window_start)
     WHERE r.outcome = %s AND r.window_seconds = %s AND r.window_start = %s
       AND c.threshold = %s
"""
LEASE_COMPLETE_SQL = """
    UPDATE fuelops_correction_reconciliation_alert_retry_state AS s
       SET completed_at = transaction_timestamp(),
           lease_token = NULL,
           lease_expires_at = NULL
      FROM fuelops_correction_reconciliation_alert_claim AS c
     WHERE s.outcome = %s AND s.window_seconds = %s AND s.window_start = %s
       AND c.outcome = s.outcome
       AND c.window_seconds = s.window_seconds
       AND c.window_start = s.window_start
       AND c.threshold = %s
       AND s.generation = %s
       AND s.lease_token = %s
       AND s.lease_expires_at > transaction_timestamp()
       AND s.completed_at IS NULL
       AND s.dead_lettered_at IS NULL
    RETURNING s.outcome
"""
LEASE_COMPLETE_EXISTS_SQL = """
    SELECT 1
      FROM fuelops_correction_reconciliation_alert_receipt AS r
      JOIN fuelops_correction_reconciliation_alert_claim AS c
        USING (outcome, window_seconds, window_start)
      JOIN fuelops_correction_reconciliation_alert_retry_state AS s
        USING (outcome, window_seconds, window_start)
     WHERE r.outcome = %s AND r.window_seconds = %s AND r.window_start = %s
       AND c.threshold = %s
       AND s.generation = %s
       AND s.completed_at IS NOT NULL
"""


def _bounded_int(value, maximum):
    return (not isinstance(value, bool) and isinstance(value, int)
            and 1 <= value <= maximum)


def _window_text(value, window_seconds):
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("invalid reconciliation outbox window")
    value = value.astimezone(timezone.utc)
    if value.microsecond or value < _EPOCH:
        raise ValueError("invalid reconciliation outbox window")
    seconds = int((value - _EPOCH).total_seconds())
    if seconds % window_seconds:
        raise ValueError("invalid reconciliation outbox window")
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def _entry(outcome, window_seconds, window_start, count):
    if (not isinstance(outcome, str) or outcome not in _ALERTABLE
            or not _bounded_int(window_seconds, 3600)
            or not _bounded_int(count, 1000)):
        raise ValueError("invalid reconciliation outbox entry")
    return {
        "event": _EVENT, "outcome": outcome, "count": count,
        "window_seconds": window_seconds,
        "window_start": _window_text(window_start, window_seconds),
    }


def entry_key(entry):
    """Validate an entry and return its stable database key and threshold."""
    if not isinstance(entry, dict) or set(entry) != _FIELDS or entry["event"] != _EVENT:
        raise ValueError("invalid reconciliation outbox entry")
    text = entry["window_start"]
    if not isinstance(text, str) or not _UTC_SECOND.fullmatch(text):
        raise ValueError("invalid reconciliation outbox entry")
    try:
        start = datetime.fromisoformat(text[:-1] + "+00:00")
        canonical = _entry(
            entry["outcome"], entry["window_seconds"], start, entry["count"],
        )
    except (ValueError, OverflowError):
        raise ValueError("invalid reconciliation outbox entry") from None
    if canonical != entry:
        raise ValueError("invalid reconciliation outbox entry")
    return (entry["outcome"], entry["window_seconds"], start, entry["count"])


class SyntheticReconciliationAlertOutbox:
    """Read pending handoffs and explicitly acknowledge a synthetic receipt.

    The trusted scope supplies an idle READ COMMITTED connection in the
    isolated schema. Legacy pending reads do not reserve work. The optional
    lease-aware acknowledgement is used by the durable retry consumer and
    completes retry state in the same transaction as the append-only receipt.
    """

    def __init__(self, connection_scope):
        if not callable(connection_scope):
            raise ValueError("connection scope must be callable")
        self.connection_scope = connection_scope

    def pending(self, *, deadline, limit=20):
        """Return at most 100 unacknowledged entries in stable order."""
        if not _bounded_int(limit, 100):
            raise ValueError("outbox limit must be an integer from 1 to 100")
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def read():
                rows = connection.execute(PENDING_SQL, (limit,)).fetchall()
                if len(rows) > limit:
                    raise ValueError("invalid reconciliation outbox result")
                entries, keys = [], set()
                for row in rows:
                    if not isinstance(row, (tuple, list)) or len(row) != 4:
                        raise ValueError("invalid reconciliation outbox result")
                    entry = _entry(row[0], row[1], row[2], row[3])
                    key = (entry["outcome"], entry["window_seconds"], entry["window_start"])
                    if key in keys:
                        raise ValueError("invalid reconciliation outbox result")
                    keys.add(key)
                    entries.append(entry)
                return entries

            return run_read_transaction(connection, read, deadline=deadline)

    def acknowledge(self, entry, *, deadline, lease_token=None, generation=None):
        """Append one explicit receipt; identical acknowledgement is a no-op.

        When a retry lease is supplied, it must still be current. Completion
        and receipt insertion share one transaction, so an ambiguous commit
        cannot leave a completed receipt with an active retry lease.
        """
        key = entry_key(entry)
        if (lease_token is None) != (generation is None):
            raise ValueError("reconciliation alert lease is incomplete")
        if lease_token is not None:
            try:
                token = str(uuid.UUID(lease_token))
            except (ValueError, TypeError, AttributeError):
                raise ValueError("invalid reconciliation alert lease") from None
            if (token != lease_token or type(generation) is not int
                    or generation < 1):
                raise ValueError("invalid reconciliation alert lease")
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                if lease_token is not None:
                    completed = connection.execute(
                        LEASE_COMPLETE_SQL, key + (generation, lease_token),
                    ).fetchone()
                    if completed is None:
                        prior = connection.execute(
                            LEASE_COMPLETE_EXISTS_SQL, key + (generation,),
                        ).fetchone()
                        if prior == (1,):
                            return False
                        raise ValueError("reconciliation alert lease lost")
                row = connection.execute(ACK_SQL, key).fetchone()
                if row is not None:
                    if row != (entry["outcome"],):
                        raise ValueError("invalid reconciliation outbox result")
                    return True
                prior = connection.execute(ACK_EXISTS_SQL, key).fetchone()
                if prior == (1,):
                    return False
                if prior is not None:
                    raise ValueError("invalid reconciliation outbox result")
                raise ValueError("unknown reconciliation outbox entry")

            return run_command_transaction(connection, write, deadline=deadline)
