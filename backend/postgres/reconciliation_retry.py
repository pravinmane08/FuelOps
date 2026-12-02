"""Durable, bounded retry scheduling for the synthetic reconciliation outbox.

Workers are invoked explicitly. This module does not start a scheduler, call a
provider, or persist provider responses, credentials or request data. An
authorized requeue persists only reviewer identifiers returned by its trusted
authorization callback.
"""
import math
import re
import uuid

from postgres.reconciliation_outbox import _entry, entry_key
from postgres.transaction_retry import run_command_transaction, run_read_transaction

RETRYABLE_FAILURE_CODES = frozenset({
    "alert_transport_unavailable",
    "request_deadline_exceeded",
    "commit_outcome_unknown",
})
_FAILURE_CODES = RETRYABLE_FAILURE_CODES | frozenset({
    "alert_transport_unconfirmed",
    "alert_transport_failed",
    "alert_rate_limited",
    "unclassified_failure",
    "worker_lease_expired",
})
_REQUEUE_REASONS = frozenset({
    "provider_configuration_fixed",
    "operator_reviewed",
    "false_positive_rechecked",
})
_REVIEWER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

RECONCILE_RECEIPTS_SQL = """
    UPDATE fuelops_correction_reconciliation_alert_retry_state AS s
       SET completed_at = r.acknowledged_at,
           lease_token = NULL,
           lease_expires_at = NULL
      FROM fuelops_correction_reconciliation_alert_receipt AS r
     WHERE r.outcome = s.outcome
       AND r.window_seconds = s.window_seconds
       AND r.window_start = s.window_start
       AND s.completed_at IS NULL
       AND s.dead_lettered_at IS NULL
"""

EXPIRE_SQL = """
    WITH expired AS (
        UPDATE fuelops_correction_reconciliation_alert_retry_state AS s
           SET lease_token = NULL,
               lease_expires_at = NULL,
               dead_lettered_at = transaction_timestamp(),
               last_failure_code = 'worker_lease_expired'
         WHERE s.attempt_count >= %s
           AND s.lease_token IS NOT NULL
           AND s.lease_expires_at <= transaction_timestamp()
           AND s.dead_lettered_at IS NULL
           AND s.completed_at IS NULL
           AND NOT EXISTS (
               SELECT 1
                 FROM fuelops_correction_reconciliation_alert_receipt AS r
                WHERE r.outcome = s.outcome
                  AND r.window_seconds = s.window_seconds
                  AND r.window_start = s.window_start
           )
        RETURNING s.outcome, s.window_seconds, s.window_start,
                  s.generation, s.attempt_count, s.last_failure_code,
                  s.dead_lettered_at
    )
    INSERT INTO fuelops_correction_reconciliation_alert_dead_letter
        (outcome, window_seconds, window_start, generation,
         attempt_count, failure_code, dead_lettered_at)
    SELECT outcome, window_seconds, window_start, generation,
           attempt_count, last_failure_code, dead_lettered_at
      FROM expired
"""

CLAIM_DUE_SQL = """
    WITH candidates AS (
        SELECT s.outcome, s.window_seconds, s.window_start
          FROM fuelops_correction_reconciliation_alert_retry_state AS s
          JOIN fuelops_correction_reconciliation_alert_claim AS c
            USING (outcome, window_seconds, window_start)
          LEFT JOIN fuelops_correction_reconciliation_alert_receipt AS r
            USING (outcome, window_seconds, window_start)
         WHERE r.outcome IS NULL
           AND s.completed_at IS NULL
           AND s.dead_lettered_at IS NULL
           AND s.attempt_count < %s
           AND s.next_attempt_at <= transaction_timestamp()
           AND (s.lease_token IS NULL OR
                s.lease_expires_at <= transaction_timestamp())
         ORDER BY s.next_attempt_at, s.window_start,
                  s.window_seconds, s.outcome
         LIMIT %s
         FOR UPDATE OF s SKIP LOCKED
    ),
    claimed AS (
        UPDATE fuelops_correction_reconciliation_alert_retry_state AS s
           SET attempt_count = s.attempt_count + 1,
               lease_token = gen_random_uuid(),
               lease_expires_at = transaction_timestamp() +
                                  (%s * interval '1 second')
          FROM candidates AS q
         WHERE q.outcome = s.outcome
           AND q.window_seconds = s.window_seconds
           AND q.window_start = s.window_start
        RETURNING s.outcome, s.window_seconds, s.window_start,
                  s.generation, s.attempt_count, s.lease_token,
                  s.next_attempt_at
    )
    SELECT q.outcome, q.window_seconds, q.window_start, c.threshold,
           q.lease_token::text, q.generation, q.attempt_count
      FROM claimed AS q
      JOIN fuelops_correction_reconciliation_alert_claim AS c
        USING (outcome, window_seconds, window_start)
     ORDER BY q.next_attempt_at, q.window_start, q.window_seconds, q.outcome
"""

RECORD_FAILURE_SQL = """
    WITH changed AS (
        UPDATE fuelops_correction_reconciliation_alert_retry_state AS s
           SET lease_token = NULL,
               lease_expires_at = NULL,
               last_failure_code = %s,
               dead_lettered_at = CASE
                   WHEN %s OR s.attempt_count >= %s
                   THEN transaction_timestamp() ELSE NULL END,
               next_attempt_at = CASE
                   WHEN %s OR s.attempt_count >= %s
                   THEN s.next_attempt_at
                   ELSE transaction_timestamp() + (%s * interval '1 second')
               END
         WHERE s.outcome = %s
           AND s.window_seconds = %s
           AND s.window_start = %s
           AND s.generation = %s
           AND s.lease_token = %s
           AND s.attempt_count = %s
           AND s.completed_at IS NULL
           AND s.dead_lettered_at IS NULL
           AND EXISTS (
               SELECT 1
                 FROM fuelops_correction_reconciliation_alert_claim AS c
                WHERE c.outcome = s.outcome
                  AND c.window_seconds = s.window_seconds
                  AND c.window_start = s.window_start
                  AND c.threshold = %s
           )
        RETURNING s.outcome, s.window_seconds, s.window_start,
                  s.generation, s.attempt_count, s.last_failure_code,
                  s.dead_lettered_at
    ),
    logged AS (
        INSERT INTO fuelops_correction_reconciliation_alert_dead_letter
            (outcome, window_seconds, window_start, generation,
             attempt_count, failure_code, dead_lettered_at)
        SELECT outcome, window_seconds, window_start, generation,
               attempt_count, last_failure_code, dead_lettered_at
          FROM changed
         WHERE dead_lettered_at IS NOT NULL
        RETURNING id
    )
    SELECT attempt_count, (dead_lettered_at IS NOT NULL)
      FROM changed
"""

DEAD_LETTERS_SQL = """
    SELECT d.outcome, d.window_seconds, d.window_start, c.threshold,
           d.generation, d.attempt_count, d.failure_code, d.dead_lettered_at
      FROM fuelops_correction_reconciliation_alert_dead_letter AS d
      JOIN fuelops_correction_reconciliation_alert_claim AS c
        USING (outcome, window_seconds, window_start)
     WHERE NOT EXISTS (
         SELECT 1
           FROM fuelops_correction_reconciliation_alert_requeue AS q
          WHERE q.outcome = d.outcome
            AND q.window_seconds = d.window_seconds
            AND q.window_start = d.window_start
            AND q.generation = d.generation + 1
     )
     ORDER BY d.dead_lettered_at, d.id
     LIMIT %s
"""

REQUEUE_SQL = """
    WITH changed AS (
        UPDATE fuelops_correction_reconciliation_alert_retry_state AS s
           SET generation = s.generation + 1,
               attempt_count = 0,
               next_attempt_at = transaction_timestamp(),
               lease_token = NULL,
               lease_expires_at = NULL,
               last_failure_code = NULL,
               dead_lettered_at = NULL
         WHERE s.outcome = %s
           AND s.window_seconds = %s
           AND s.window_start = %s
           AND s.generation = %s
           AND s.dead_lettered_at IS NOT NULL
           AND s.completed_at IS NULL
           AND EXISTS (
               SELECT 1
                 FROM fuelops_correction_reconciliation_alert_dead_letter AS d
                WHERE d.outcome = s.outcome
                  AND d.window_seconds = s.window_seconds
                  AND d.window_start = s.window_start
                  AND d.generation = s.generation
           )
           AND NOT EXISTS (
               SELECT 1
                 FROM fuelops_correction_reconciliation_alert_requeue AS q
                WHERE q.outcome = s.outcome
                  AND q.window_seconds = s.window_seconds
                  AND q.window_start = s.window_start
                  AND q.generation = s.generation + 1
           )
        RETURNING s.outcome, s.window_seconds, s.window_start, s.generation
    )
    INSERT INTO fuelops_correction_reconciliation_alert_requeue
        (outcome, window_seconds, window_start, generation, reason_code,
         reviewer_tenant, reviewer_actor)
    SELECT outcome, window_seconds, window_start, generation, %s, %s, %s
      FROM changed
    RETURNING generation
"""


class SyntheticReconciliationAlertRetryQueue:
    """Durable lease, retry, dead-letter and authorized requeue boundary.

    A claim increments the attempt count and acquires a bounded lease using
    SKIP LOCKED. A crashed worker is reclaimable after lease expiry. Classified
    transient failures receive deterministic capped backoff; unknown failures
    are dead-lettered immediately. Requeue requires an injected authorization
    callback and appends a reason-coded event with verified reviewer attribution.
    """

    def __init__(self, connection_scope, *, max_attempts=5,
                 lease_seconds=30, base_delay_seconds=5,
                 max_delay_seconds=300, authorize_requeue=None):
        if not callable(connection_scope):
            raise ValueError("connection scope must be callable")
        if type(max_attempts) is not int or not 1 <= max_attempts <= 5:
            raise ValueError("retry attempts must be between 1 and 5")
        if type(lease_seconds) is not int or not 5 <= lease_seconds <= 600:
            raise ValueError("retry lease must be between 5 and 600 seconds")
        for value, name in ((base_delay_seconds, "base retry delay"),
                            (max_delay_seconds, "maximum retry delay")):
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value <= 0):
                raise ValueError(name + " must be finite and positive")
        if base_delay_seconds > max_delay_seconds or max_delay_seconds > 3600:
            raise ValueError("retry delay bounds are invalid")
        if authorize_requeue is not None and not callable(authorize_requeue):
            raise ValueError("requeue authorization must be callable")
        self.connection_scope = connection_scope
        self.max_attempts = max_attempts
        self.lease_seconds = lease_seconds
        self.base_delay_seconds = float(base_delay_seconds)
        self.max_delay_seconds = float(max_delay_seconds)
        self.authorize_requeue = authorize_requeue

    def claim_due(self, *, deadline, limit=20):
        """Lease a bounded batch; concurrent workers skip already leased rows."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("retry claim limit must be between 1 and 100")
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                connection.execute(RECONCILE_RECEIPTS_SQL)
                connection.execute(EXPIRE_SQL, (self.max_attempts,))
                rows = connection.execute(CLAIM_DUE_SQL, (
                    self.max_attempts, limit, self.lease_seconds,
                )).fetchall()
                if not isinstance(rows, list) or len(rows) > limit:
                    raise ValueError("invalid reconciliation retry claim result")
                claimed, keys = [], set()
                for row in rows:
                    if not isinstance(row, (tuple, list)) or len(row) != 7:
                        raise ValueError("invalid reconciliation retry claim result")
                    entry = _entry(row[0], row[1], row[2], row[3])
                    key = (entry["outcome"], entry["window_seconds"], entry["window_start"])
                    token = row[4]
                    try:
                        canonical_token = str(uuid.UUID(token))
                    except (ValueError, TypeError, AttributeError):
                        raise ValueError("invalid reconciliation retry claim result") from None
                    if (key in keys or canonical_token != token or
                            type(row[5]) is not int or row[5] < 1 or
                            type(row[6]) is not int or not 1 <= row[6] <= self.max_attempts):
                        raise ValueError("invalid reconciliation retry claim result")
                    keys.add(key)
                    claimed.append({
                        "entry": entry,
                        "lease_token": token,
                        "generation": row[5],
                        "attempt": row[6],
                    })
                return claimed

            return run_command_transaction(connection, write, deadline=deadline)

    def record_failure(self, entry, *, lease_token, generation, attempt,
                       failure_code, deadline):
        """Schedule a retry or append a dead-letter event for a claimed item."""
        key = entry_key(entry)
        try:
            token = str(uuid.UUID(lease_token))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("invalid reconciliation retry lease") from None
        if (token != lease_token or type(generation) is not int or generation < 1
                or type(attempt) is not int or not 1 <= attempt <= self.max_attempts
                or not isinstance(failure_code, str)
                or failure_code not in _FAILURE_CODES):
            raise ValueError("invalid reconciliation retry failure")
        retryable = failure_code in RETRYABLE_FAILURE_CODES
        dead = not retryable or attempt >= self.max_attempts
        delay = 0.0 if dead else min(
            self.base_delay_seconds * (2 ** (attempt - 1)),
            self.max_delay_seconds,
        )
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                row = connection.execute(RECORD_FAILURE_SQL, (
                    failure_code, dead, self.max_attempts,
                    dead, self.max_attempts, delay,
                    key[0], key[1], key[2], generation, token, attempt, key[3],
                )).fetchone()
                if row is None:
                    return {"status": "lease_lost", "attempt": attempt}
                if (not isinstance(row, (tuple, list)) or len(row) != 2
                        or type(row[0]) is not int or type(row[1]) is not bool):
                    raise ValueError("invalid reconciliation retry failure result")
                return {
                    "status": "dead_lettered" if row[1] else "retry_scheduled",
                    "attempt": row[0],
                    "delay_seconds": delay if not row[1] else 0.0,
                }

            return run_command_transaction(connection, write, deadline=deadline)

    def dead_letters(self, *, deadline, limit=50):
        """Read unresolved dead-letter events without exposing identity data."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("dead-letter limit must be between 1 and 100")
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def read():
                rows = connection.execute(DEAD_LETTERS_SQL, (limit,)).fetchall()
                if not isinstance(rows, list) or len(rows) > limit:
                    raise ValueError("invalid reconciliation dead-letter result")
                result = []
                for row in rows:
                    if not isinstance(row, (tuple, list)) or len(row) != 8:
                        raise ValueError("invalid reconciliation dead-letter result")
                    entry = _entry(row[0], row[1], row[2], row[3])
                    if (type(row[4]) is not int or row[4] < 1 or
                            type(row[5]) is not int or not 1 <= row[5] <= 5 or
                            row[6] not in _FAILURE_CODES):
                        raise ValueError("invalid reconciliation dead-letter result")
                    result.append({
                        "entry": entry,
                        "generation": row[4],
                        "attempt_count": row[5],
                        "failure_code": row[6],
                        "dead_lettered_at": row[7],
                    })
                return result

            return run_read_transaction(connection, read, deadline=deadline)

    def requeue_dead_letter(self, entry, *, generation, reason_code,
                            reviewer, deadline):
        """Requeue after trusted authorization returns the verified reviewer.

        The callback validates the supplied reviewer against the trusted
        identity boundary and returns exactly {"tenant": ..., "actor": ...}.
        Those normalized identifiers, not caller-selected fields, are stored
        in the append-only requeue event. Boolean authorization is insufficient.
        """
        key = entry_key(entry)
        if (type(generation) is not int or generation < 1
                or not isinstance(reason_code, str)
                or reason_code not in _REQUEUE_REASONS):
            raise ValueError("invalid reconciliation dead-letter requeue")
        if self.authorize_requeue is None:
            raise PermissionError("dead-letter requeue authorization unavailable")
        try:
            authorized = self.authorize_requeue(reviewer, dict(entry), reason_code)
        except Exception:
            raise PermissionError("dead-letter requeue forbidden") from None
        if (type(authorized) is not dict
                or set(authorized) != {"tenant", "actor"}):
            raise PermissionError("dead-letter requeue forbidden")
        reviewer_tenant = authorized["tenant"]
        reviewer_actor = authorized["actor"]
        if (not isinstance(reviewer_tenant, str)
                or not _REVIEWER_ID.fullmatch(reviewer_tenant)
                or not isinstance(reviewer_actor, str)
                or not _REVIEWER_ID.fullmatch(reviewer_actor)):
            raise PermissionError("dead-letter requeue forbidden")
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                row = connection.execute(REQUEUE_SQL, (
                    key[0], key[1], key[2], generation, reason_code,
                    reviewer_tenant, reviewer_actor,
                )).fetchone()
                if row is None:
                    return False
                if (not isinstance(row, (tuple, list)) or len(row) != 1
                        or row[0] != generation + 1):
                    raise ValueError("invalid reconciliation dead-letter requeue result")
                return True

            return run_command_transaction(connection, write, deadline=deadline)
