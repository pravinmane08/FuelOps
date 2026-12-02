"""Durable leased delivery for synthetic certificate-health transitions.

Workers are explicitly invoked. This module starts no scheduler, calls no
provider, and persists only fixed failure codes plus opaque monitor/sequence
references. Delivery is at-least-once; sinks must deduplicate by idempotency key.
"""
import math
import re
import uuid

from postgres.certificate_transition_outbox import _make_entry, entry_key
from postgres.transaction_retry import run_command_transaction, run_read_transaction

RETRYABLE_FAILURE_CODES = frozenset({
    "certificate_delivery_unavailable",
    "request_deadline_exceeded",
    "commit_outcome_unknown",
})
_FAILURE_CODES = RETRYABLE_FAILURE_CODES | frozenset({
    "certificate_delivery_unconfirmed",
    "certificate_delivery_failed",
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
    UPDATE fuelops_certificate_health_transition_retry_state AS s
       SET completed_at = r.acknowledged_at,
           lease_token = NULL,
           lease_expires_at = NULL
      FROM fuelops_certificate_health_transition_receipt AS r
     WHERE r.monitor_id = s.monitor_id
       AND r.sequence = s.sequence
       AND s.completed_at IS NULL
       AND s.dead_lettered_at IS NULL
"""
EXPIRE_SQL = """
    WITH expired AS (
        UPDATE fuelops_certificate_health_transition_retry_state AS s
           SET lease_token = NULL,
               lease_expires_at = NULL,
               dead_lettered_at = transaction_timestamp(),
               last_failure_code = 'worker_lease_expired'
         WHERE s.attempt_count >= %s
           AND s.lease_token IS NOT NULL
           AND s.lease_expires_at <= transaction_timestamp()
           AND s.dead_lettered_at IS NULL
           AND s.completed_at IS NULL
        RETURNING s.monitor_id, s.sequence, s.generation,
                  s.attempt_count, s.last_failure_code, s.dead_lettered_at
    )
    INSERT INTO fuelops_certificate_health_transition_dead_letter
        (monitor_id, sequence, generation, attempt_count,
         failure_code, dead_lettered_at)
    SELECT monitor_id, sequence, generation, attempt_count,
           last_failure_code, dead_lettered_at
      FROM expired
"""
CLAIM_DUE_SQL = """
    WITH candidates AS (
        SELECT s.monitor_id, s.sequence
          FROM fuelops_certificate_health_transition_retry_state AS s
          LEFT JOIN fuelops_certificate_health_transition_receipt AS r
            USING (monitor_id, sequence)
         WHERE r.monitor_id IS NULL
           AND s.completed_at IS NULL
           AND s.dead_lettered_at IS NULL
           AND s.attempt_count < %s
           AND s.next_attempt_at <= transaction_timestamp()
           AND (s.lease_token IS NULL OR
                s.lease_expires_at <= transaction_timestamp())
         ORDER BY s.next_attempt_at, s.monitor_id, s.sequence
         LIMIT %s
         FOR UPDATE OF s SKIP LOCKED
    ),
    claimed AS (
        UPDATE fuelops_certificate_health_transition_retry_state AS s
           SET attempt_count = s.attempt_count + 1,
               lease_token = gen_random_uuid(),
               lease_expires_at = transaction_timestamp() +
                                  (%s * interval '1 second')
          FROM candidates AS q
         WHERE q.monitor_id = s.monitor_id
           AND q.sequence = s.sequence
        RETURNING s.monitor_id, s.sequence, s.generation,
                  s.attempt_count, s.lease_token, s.next_attempt_at
    )
    SELECT o.monitor_id, o.sequence, o.transition, o.state,
           o.idempotency_key, c.lease_token::text,
           c.generation, c.attempt_count
      FROM claimed AS c
      JOIN fuelops_certificate_health_transition_outbox AS o
        USING (monitor_id, sequence)
     ORDER BY c.next_attempt_at, c.monitor_id, c.sequence
"""
RECORD_FAILURE_SQL = """
    WITH changed AS (
        UPDATE fuelops_certificate_health_transition_retry_state AS s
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
         WHERE s.monitor_id = %s
           AND s.sequence = %s
           AND s.generation = %s
           AND s.lease_token = %s
           AND s.attempt_count = %s
           AND s.completed_at IS NULL
           AND s.dead_lettered_at IS NULL
           AND EXISTS (
               SELECT 1
                 FROM fuelops_certificate_health_transition_outbox AS o
                WHERE o.monitor_id = s.monitor_id
                  AND o.sequence = s.sequence
                  AND o.idempotency_key = %s
           )
        RETURNING s.monitor_id, s.sequence, s.generation,
                  s.attempt_count, s.last_failure_code, s.dead_lettered_at
    ),
    logged AS (
        INSERT INTO fuelops_certificate_health_transition_dead_letter
            (monitor_id, sequence, generation, attempt_count,
             failure_code, dead_lettered_at)
        SELECT monitor_id, sequence, generation, attempt_count,
               last_failure_code, dead_lettered_at
          FROM changed
         WHERE dead_lettered_at IS NOT NULL
        RETURNING id
    )
    SELECT attempt_count, (dead_lettered_at IS NOT NULL)
      FROM changed
"""
DEAD_LETTERS_SQL = """
    SELECT o.monitor_id, o.sequence, o.transition, o.state,
           o.idempotency_key, d.generation, d.attempt_count,
           d.failure_code, d.dead_lettered_at
      FROM fuelops_certificate_health_transition_dead_letter AS d
      JOIN fuelops_certificate_health_transition_outbox AS o
        USING (monitor_id, sequence)
     WHERE NOT EXISTS (
         SELECT 1
           FROM fuelops_certificate_health_transition_requeue AS q
          WHERE q.monitor_id = d.monitor_id
            AND q.sequence = d.sequence
            AND q.generation = d.generation + 1
     )
     ORDER BY d.dead_lettered_at, d.id
     LIMIT %s
"""
REQUEUE_SQL = """
    WITH changed AS (
        UPDATE fuelops_certificate_health_transition_retry_state AS s
           SET generation = s.generation + 1,
               attempt_count = 0,
               next_attempt_at = transaction_timestamp(),
               lease_token = NULL,
               lease_expires_at = NULL,
               last_failure_code = NULL,
               dead_lettered_at = NULL
         WHERE s.monitor_id = %s
           AND s.sequence = %s
           AND s.generation = %s
           AND s.dead_lettered_at IS NOT NULL
           AND s.completed_at IS NULL
           AND EXISTS (
               SELECT 1
                 FROM fuelops_certificate_health_transition_dead_letter AS d
                WHERE d.monitor_id = s.monitor_id
                  AND d.sequence = s.sequence
                  AND d.generation = s.generation
           )
           AND NOT EXISTS (
               SELECT 1
                 FROM fuelops_certificate_health_transition_requeue AS q
                WHERE q.monitor_id = s.monitor_id
                  AND q.sequence = s.sequence
                  AND q.generation = s.generation + 1
           )
        RETURNING s.monitor_id, s.sequence, s.generation
    )
    INSERT INTO fuelops_certificate_health_transition_requeue
        (monitor_id, sequence, generation, reason_code,
         reviewer_tenant, reviewer_actor)
    SELECT monitor_id, sequence, generation, %s, %s, %s
      FROM changed
    RETURNING generation
"""


def _valid_lease(token, generation, attempt=None, max_attempts=5):
    try:
        canonical = str(uuid.UUID(token))
    except (ValueError, TypeError, AttributeError):
        return False
    return (
        canonical == token
        and type(generation) is int
        and 1 <= generation <= 1_000_000
        and (attempt is None or
             type(attempt) is int and 1 <= attempt <= max_attempts)
    )


class SyntheticCertificateHealthRetryQueue:
    """Durable lease/retry/dead-letter boundary for certificate transitions.

    A claim increments one bounded attempt and leases it with SKIP LOCKED.
    Classified transient failures receive capped exponential backoff; unknown
    failures dead-letter immediately. Requeue requires trusted authorization
    and appends a reason-coded event with verified synthetic reviewer identity.
    """

    def __init__(self, connection_scope, *, max_attempts=5, lease_seconds=30,
                 base_delay_seconds=5, max_delay_seconds=300,
                 authorize_requeue=None):
        if not callable(connection_scope):
            raise ValueError("certificate_health_connection_scope_required")
        if type(max_attempts) is not int or not 1 <= max_attempts <= 5:
            raise ValueError("certificate_health_retry_attempts_invalid")
        if type(lease_seconds) is not int or not 5 <= lease_seconds <= 600:
            raise ValueError("certificate_health_retry_lease_invalid")
        for value in (base_delay_seconds, max_delay_seconds):
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value <= 0):
                raise ValueError("certificate_health_retry_delay_invalid")
        if (base_delay_seconds > max_delay_seconds
                or max_delay_seconds > 3600):
            raise ValueError("certificate_health_retry_delay_invalid")
        if (authorize_requeue is not None
                and not callable(authorize_requeue)):
            raise ValueError("certificate_health_requeue_authorizer_invalid")
        self.connection_scope = connection_scope
        self.max_attempts = max_attempts
        self.lease_seconds = lease_seconds
        self.base_delay_seconds = float(base_delay_seconds)
        self.max_delay_seconds = float(max_delay_seconds)
        self.authorize_requeue = authorize_requeue

    def claim_due(self, *, deadline, limit=20):
        """Lease at most 100 due events; other workers skip current leases."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("certificate_health_retry_limit_invalid")
        if not callable(getattr(deadline, "remaining", None)):
            raise ValueError("certificate_health_deadline_required")
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                connection.execute(RECONCILE_RECEIPTS_SQL)
                connection.execute(EXPIRE_SQL, (self.max_attempts,))
                rows = connection.execute(CLAIM_DUE_SQL, (
                    self.max_attempts, limit, self.lease_seconds,
                )).fetchall()
                if not isinstance(rows, (tuple, list)) or len(rows) > limit:
                    raise ValueError("certificate_health_retry_result_invalid")
                claimed, seen = [], set()
                for row in rows:
                    if not isinstance(row, (tuple, list)) or len(row) != 8:
                        raise ValueError("certificate_health_retry_result_invalid")
                    entry = _make_entry(row[0], row[1], row[2], row[3], row[4])
                    key = (entry["monitor"], entry["sequence"])
                    if (key in seen
                            or not _valid_lease(row[5], row[6], row[7],
                                                self.max_attempts)):
                        raise ValueError("certificate_health_retry_result_invalid")
                    seen.add(key)
                    claimed.append({
                        "entry": entry,
                        "lease_token": row[5],
                        "generation": row[6],
                        "attempt": row[7],
                    })
                return claimed
            return run_command_transaction(connection, write, deadline=deadline)

    def record_failure(self, entry, *, lease_token, generation, attempt,
                       failure_code, deadline):
        """Schedule a retry or append one immutable dead-letter event."""
        key = entry_key(entry)
        if (not _valid_lease(lease_token, generation, attempt,
                             self.max_attempts)
                or not isinstance(failure_code, str)
                or failure_code not in _FAILURE_CODES):
            raise ValueError("certificate_health_retry_failure_invalid")
        retryable = failure_code in RETRYABLE_FAILURE_CODES
        dead = not retryable or attempt >= self.max_attempts
        delay = 0.0 if dead else min(
            self.base_delay_seconds * (2 ** (attempt - 1)),
            self.max_delay_seconds,
        )
        if not callable(getattr(deadline, "remaining", None)):
            raise ValueError("certificate_health_deadline_required")
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                row = connection.execute(RECORD_FAILURE_SQL, (
                    failure_code, dead, self.max_attempts,
                    dead, self.max_attempts, delay,
                    key[0], key[1], generation, lease_token, attempt, key[2],
                )).fetchone()
                if row is None:
                    return {"status": "lease_lost", "attempt": attempt}
                if (not isinstance(row, (tuple, list)) or len(row) != 2
                        or type(row[0]) is not int or type(row[1]) is not bool):
                    raise ValueError("certificate_health_retry_failure_result_invalid")
                return {
                    "status": "dead_lettered" if row[1] else "retry_scheduled",
                    "attempt": row[0],
                    "delay_seconds": delay if not row[1] else 0.0,
                }
            return run_command_transaction(connection, write, deadline=deadline)

    def dead_letters(self, *, deadline, limit=50):
        """Read unresolved dead-letter events without provider or certificate data."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("certificate_health_dead_letter_limit_invalid")
        if not callable(getattr(deadline, "remaining", None)):
            raise ValueError("certificate_health_deadline_required")
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def read():
                rows = connection.execute(DEAD_LETTERS_SQL, (limit,)).fetchall()
                if not isinstance(rows, (tuple, list)) or len(rows) > limit:
                    raise ValueError("certificate_health_dead_letter_result_invalid")
                result = []
                for row in rows:
                    if not isinstance(row, (tuple, list)) or len(row) != 9:
                        raise ValueError("certificate_health_dead_letter_result_invalid")
                    entry = _make_entry(row[0], row[1], row[2], row[3], row[4])
                    if (type(row[5]) is not int or not 1 <= row[5] <= 1_000_000
                            or type(row[6]) is not int
                            or not 1 <= row[6] <= self.max_attempts
                            or row[7] not in _FAILURE_CODES):
                        raise ValueError("certificate_health_dead_letter_result_invalid")
                    result.append({
                        "entry": entry,
                        "generation": row[5],
                        "attempt_count": row[6],
                        "failure_code": row[7],
                        "dead_lettered_at": row[8],
                    })
                return result
            return run_read_transaction(connection, read, deadline=deadline)

    def requeue_dead_letter(self, entry, *, generation, reason_code,
                            reviewer, deadline):
        """Requeue only after trusted authorization returns verified reviewer IDs."""
        key = entry_key(entry)
        if (type(generation) is not int or not 1 <= generation < 1_000_000
                or not isinstance(reason_code, str)
                or reason_code not in _REQUEUE_REASONS):
            raise ValueError("certificate_health_dead_letter_requeue_invalid")
        if self.authorize_requeue is None:
            raise PermissionError("certificate_health_dead_letter_requeue_unavailable")
        try:
            authorized = self.authorize_requeue(reviewer, dict(entry), reason_code)
        except Exception:
            raise PermissionError("certificate_health_dead_letter_requeue_forbidden") from None
        if (type(authorized) is not dict
                or set(authorized) != {"tenant", "actor"}):
            raise PermissionError("certificate_health_dead_letter_requeue_forbidden")
        tenant, actor = authorized["tenant"], authorized["actor"]
        if (not isinstance(tenant, str) or not _REVIEWER_ID.fullmatch(tenant)
                or not isinstance(actor, str) or not _REVIEWER_ID.fullmatch(actor)):
            raise PermissionError("certificate_health_dead_letter_requeue_forbidden")
        if not callable(getattr(deadline, "remaining", None)):
            raise ValueError("certificate_health_deadline_required")
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                row = connection.execute(REQUEUE_SQL, (
                    key[0], key[1], generation, reason_code, tenant, actor,
                )).fetchone()
                if row is None:
                    return False
                if (not isinstance(row, (tuple, list)) or len(row) != 1
                        or row[0] != generation + 1):
                    raise ValueError("certificate_health_dead_letter_requeue_result_invalid")
                return True
            return run_command_transaction(connection, write, deadline=deadline)


class SyntheticCertificateHealthTransitionConsumer:
    """Run one bounded leased delivery batch against an injected sink.

    The sink must deduplicate with the event's stable idempotency key. A
    boolean False is an already-confirmed duplicate and is still acknowledged.
    No provider, network, background worker or scheduler is configured here.
    """

    def __init__(self, outbox, retry_queue, sink):
        if (not callable(getattr(outbox, "acknowledge", None))
                or not callable(getattr(retry_queue, "claim_due", None))
                or not callable(getattr(retry_queue, "record_failure", None))
                or not callable(getattr(sink, "deliver", None))):
            raise ValueError("certificate_health_delivery_dependencies_required")
        self.outbox = outbox
        self.retry_queue = retry_queue
        self.sink = sink

    def run_once(self, *, deadline, limit=20):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("certificate_health_delivery_limit_invalid")
        deadline.remaining()
        work = self.retry_queue.claim_due(deadline=deadline, limit=limit)
        if not isinstance(work, list) or len(work) > limit:
            raise ValueError("certificate_health_delivery_claim_invalid")
        confirmations = receipts = 0
        for item in work:
            if (type(item) is not dict
                    or set(item) != {"entry", "lease_token", "generation", "attempt"}):
                raise ValueError("certificate_health_delivery_claim_invalid")
            entry = item["entry"]
            entry_key(entry)
            try:
                confirmed = self.sink.deliver(dict(entry), deadline=deadline)
            except Exception as exc:
                failure_code = getattr(exc, "code", None)
                if failure_code not in _FAILURE_CODES:
                    failure_code = "unclassified_failure"
                try:
                    self.retry_queue.record_failure(
                        entry, lease_token=item["lease_token"],
                        generation=item["generation"], attempt=item["attempt"],
                        failure_code=failure_code, deadline=deadline,
                    )
                except Exception:
                    # The bounded lease expires and becomes reclaimable.
                    pass
                raise
            if type(confirmed) is not bool:
                try:
                    self.retry_queue.record_failure(
                        entry, lease_token=item["lease_token"],
                        generation=item["generation"], attempt=item["attempt"],
                        failure_code="unclassified_failure", deadline=deadline,
                    )
                except Exception:
                    pass
                raise ValueError("certificate_health_delivery_confirmation_invalid")
            deadline.remaining()
            acknowledged = self.outbox.acknowledge(
                entry, deadline=deadline, lease_token=item["lease_token"],
                generation=item["generation"],
            )
            if type(acknowledged) is not bool:
                raise ValueError("certificate_health_delivery_receipt_invalid")
            confirmations += int(confirmed)
            receipts += int(acknowledged)
        return {
            "event": "fuelops_certificate_health_delivery_batch",
            "observed": len(work),
            "new_confirmations": confirmations,
            "new_receipts": receipts,
        }
