"""Synthetic durable handoff for committed reconciliation alert claims.

The outbox is not an external delivery service or a production audit policy.
A consumer may read pending entries more than once and acknowledge only after
its own synthetic sink confirms receipt. The composite key is the consumer's
idempotency key; no request identity or caller-selected destination is used.
"""
from datetime import datetime, timezone
import re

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
    isolated schema. Pending reads do not reserve work: multiple consumers
    may see the same entry and must use its composite key idempotently.
    Acknowledgement is a separate append-only transaction, not proof that an
    external sink received anything. Never acknowledge before sink success.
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

    def acknowledge(self, entry, *, deadline):
        """Append one explicit receipt; identical acknowledgement is a no-op.

        An unknown key or mismatched threshold is rejected. An ambiguous
        commit is not replayed or treated as delivery; the caller may inspect
        pending state on a fresh lease under a separately reviewed policy.
        """
        key = entry_key(entry)
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def write():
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
