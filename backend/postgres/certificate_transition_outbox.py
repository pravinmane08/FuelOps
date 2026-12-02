"""Durable, secret-safe certificate-health transitions for synthetic monitoring.

State changes and outbox events commit in one PostgreSQL transaction. The
outbox is at-least-once: consumers must deduplicate with the stable key and
acknowledge only after their own sink confirms receipt. No provider or
scheduler is configured here.
"""
from hashlib import sha256
import re
import uuid

from postgres.transaction_retry import run_command_transaction, run_read_transaction

_EVENT = "fuelops_certificate_health_transition_v1"
_MONITOR_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_KEY = re.compile(r"^fuelops-cert-health-v1-[0-9a-f]{64}$")
_STATES = frozenset(("healthy", "warning", "unhealthy"))
_TRANSITIONS = frozenset(("alert", "recovered"))
_ENTRY_FIELDS = frozenset((
    "event", "monitor", "sequence", "transition", "state", "idempotency_key",
))

INSERT_STATE_SQL = """
    INSERT INTO fuelops_certificate_health_monitor_state
        (monitor_id, state, sequence)
    VALUES (%s, %s, %s)
    ON CONFLICT (monitor_id) DO NOTHING
    RETURNING state, sequence
"""
LOCK_STATE_SQL = """
    SELECT state, sequence
      FROM fuelops_certificate_health_monitor_state
     WHERE monitor_id = %s
     FOR UPDATE
"""
UPDATE_STATE_SQL = """
    UPDATE fuelops_certificate_health_monitor_state
       SET state = %s,
           sequence = %s,
           updated_at = GREATEST(transaction_timestamp(), updated_at)
     WHERE monitor_id = %s AND sequence = %s
    RETURNING sequence
"""
INSERT_TRANSITION_SQL = """
    INSERT INTO fuelops_certificate_health_transition_outbox
        (monitor_id, sequence, transition, state, idempotency_key)
    VALUES (%s, %s, %s, %s, %s)
    RETURNING idempotency_key
"""
PENDING_SQL = """
    SELECT o.monitor_id, o.sequence, o.transition, o.state, o.idempotency_key
      FROM fuelops_certificate_health_transition_outbox AS o
      LEFT JOIN fuelops_certificate_health_transition_receipt AS r
        USING (monitor_id, sequence)
     WHERE r.monitor_id IS NULL
     ORDER BY o.enqueued_at, o.monitor_id, o.sequence
     LIMIT %s
"""
ACK_SQL = """
    INSERT INTO fuelops_certificate_health_transition_receipt
        (monitor_id, sequence)
    SELECT o.monitor_id, o.sequence
      FROM fuelops_certificate_health_transition_outbox AS o
     WHERE o.monitor_id = %s AND o.sequence = %s
       AND o.idempotency_key = %s
    ON CONFLICT (monitor_id, sequence) DO NOTHING
    RETURNING monitor_id, sequence
"""
ACK_EXISTS_SQL = """
    SELECT 1
      FROM fuelops_certificate_health_transition_outbox AS o
      JOIN fuelops_certificate_health_transition_receipt AS r
        USING (monitor_id, sequence)
     WHERE o.monitor_id = %s AND o.sequence = %s
       AND o.idempotency_key = %s
"""
ENTRY_EXISTS_SQL = """
    SELECT 1
      FROM fuelops_certificate_health_transition_outbox
     WHERE monitor_id = %s AND sequence = %s
       AND idempotency_key = %s
"""
LEASE_COMPLETE_SQL = """
    UPDATE fuelops_certificate_health_transition_retry_state AS s
       SET completed_at = transaction_timestamp(),
           lease_token = NULL,
           lease_expires_at = NULL
      FROM fuelops_certificate_health_transition_outbox AS o
     WHERE o.monitor_id = s.monitor_id
       AND o.sequence = s.sequence
       AND o.monitor_id = %s
       AND o.sequence = %s
       AND o.idempotency_key = %s
       AND s.generation = %s
       AND s.lease_token = %s
       AND s.lease_expires_at > transaction_timestamp()
       AND s.completed_at IS NULL
       AND s.dead_lettered_at IS NULL
    RETURNING s.monitor_id, s.sequence
"""
LEASE_COMPLETE_EXISTS_SQL = """
    SELECT 1
      FROM fuelops_certificate_health_transition_outbox AS o
      JOIN fuelops_certificate_health_transition_receipt AS r
        USING (monitor_id, sequence)
      JOIN fuelops_certificate_health_transition_retry_state AS s
        USING (monitor_id, sequence)
     WHERE o.monitor_id = %s
       AND o.sequence = %s
       AND o.idempotency_key = %s
       AND s.generation = %s
       AND s.completed_at IS NOT NULL
"""
LEGACY_COMPLETE_SQL = """
    UPDATE fuelops_certificate_health_transition_retry_state AS s
       SET completed_at = transaction_timestamp()
      FROM fuelops_certificate_health_transition_outbox AS o
     WHERE o.monitor_id = s.monitor_id
       AND o.sequence = s.sequence
       AND o.monitor_id = %s
       AND o.sequence = %s
       AND o.idempotency_key = %s
       AND s.lease_token IS NULL
       AND s.dead_lettered_at IS NULL
       AND s.completed_at IS NULL
    RETURNING s.monitor_id, s.sequence
"""


def _valid_monitor_id(value):
    return isinstance(value, str) and _MONITOR_ID.fullmatch(value) is not None


def _valid_sequence(value):
    return type(value) is int and 1 <= value <= 2**63 - 1


def transition_idempotency_key(monitor_id, sequence, transition, state):
    """Return a stable opaque key for one persisted state transition."""
    if (not _valid_monitor_id(monitor_id) or not _valid_sequence(sequence)
            or not isinstance(transition, str) or transition not in _TRANSITIONS
            or not isinstance(state, str) or state not in _STATES
            or (transition == "alert" and state == "healthy")
            or (transition == "recovered" and state != "healthy")):
        raise ValueError("certificate_health_transition_invalid")
    material = "\0".join((_EVENT, monitor_id, str(sequence), transition, state))
    digest = sha256(material.encode("ascii")).hexdigest()
    return "fuelops-cert-health-v1-" + digest


def _make_entry(monitor_id, sequence, transition, state, idempotency_key=None):
    key = transition_idempotency_key(monitor_id, sequence, transition, state)
    if idempotency_key is not None and idempotency_key != key:
        raise ValueError("certificate_health_transition_invalid")
    return {
        "event": _EVENT,
        "monitor": monitor_id,
        "sequence": sequence,
        "transition": transition,
        "state": state,
        "idempotency_key": key,
    }


def entry_key(entry):
    """Validate one exact outbox item and return its database key."""
    if not isinstance(entry, dict) or set(entry) != _ENTRY_FIELDS:
        raise ValueError("certificate_health_transition_invalid")
    if entry["event"] != _EVENT:
        raise ValueError("certificate_health_transition_invalid")
    canonical = _make_entry(
        entry["monitor"], entry["sequence"], entry["transition"],
        entry["state"], entry["idempotency_key"],
    )
    if canonical != entry:
        raise ValueError("certificate_health_transition_invalid")
    return (entry["monitor"], entry["sequence"], entry["idempotency_key"])


def _result(monitor_id, state, transition, sequence, queued=False, key=None):
    return {
        "event": _EVENT,
        "monitor": monitor_id,
        "state": state,
        "transition": transition,
        "sequence": sequence,
        "queued": queued,
        "idempotency_key": key,
    }


class SyntheticCertificateHealthTransitionOutbox:
    """Persist normalized monitor state and append transition events atomically.

    monitor_id is an opaque, non-PII configuration handle, never a
    certificate subject, serial, fingerprint, hostname or station identifier.
    connection_scope must provide an idle READ COMMITTED connection lease.
    """

    def __init__(self, connection_scope):
        if not callable(connection_scope):
            raise ValueError("certificate_health_connection_scope_required")
        self.connection_scope = connection_scope

    def observe_state(self, monitor_id, state, *, deadline):
        """Persist one observation and return only a normalized transition fact.

        An initial healthy observation establishes a baseline without an
        alert. Initial warning/unhealthy observations enqueue an alert. Later
        changes enqueue alert or recovered events with a DB-persisted sequence,
        so process restarts cannot reset idempotency.
        """
        if not _valid_monitor_id(monitor_id):
            raise ValueError("certificate_health_monitor_id_invalid")
        if not isinstance(state, str) or state not in _STATES:
            raise ValueError("certificate_health_state_invalid")
        if not callable(getattr(deadline, "remaining", None)):
            raise ValueError("certificate_health_deadline_required")
        deadline.remaining()
        initial_sequence = 0 if state == "healthy" else 1

        with self.connection_scope(deadline=deadline) as connection:
            def write():
                inserted = connection.execute(
                    INSERT_STATE_SQL,
                    (monitor_id, state, initial_sequence),
                ).fetchone()
                if inserted is not None:
                    if inserted != (state, initial_sequence):
                        raise ValueError("certificate_health_state_result_invalid")
                    if state == "healthy":
                        return _result(monitor_id, state, "unchanged", 0)
                    return self._append_transition(
                        connection, monitor_id, 1, "alert", state,
                    )

                current = connection.execute(
                    LOCK_STATE_SQL, (monitor_id,),
                ).fetchone()
                if (not isinstance(current, (tuple, list)) or len(current) != 2
                        or not isinstance(current[0], str) or current[0] not in _STATES
                        or type(current[1]) is not int or current[1] < 0):
                    raise ValueError("certificate_health_state_result_invalid")
                previous_state, previous_sequence = current
                if previous_state == state:
                    return _result(
                        monitor_id, state, "unchanged", previous_sequence,
                    )

                sequence = previous_sequence + 1
                transition = "recovered" if state == "healthy" else "alert"
                updated = connection.execute(
                    UPDATE_STATE_SQL,
                    (state, sequence, monitor_id, previous_sequence),
                ).fetchone()
                if updated != (sequence,):
                    raise ValueError("certificate_health_state_update_failed")
                return self._append_transition(
                    connection, monitor_id, sequence, transition, state,
                )

            return run_command_transaction(connection, write, deadline=deadline)

    @staticmethod
    def _append_transition(connection, monitor_id, sequence, transition, state):
        entry = _make_entry(monitor_id, sequence, transition, state)
        row = connection.execute(
            INSERT_TRANSITION_SQL,
            (monitor_id, sequence, transition, state, entry["idempotency_key"]),
        ).fetchone()
        if row != (entry["idempotency_key"],):
            raise ValueError("certificate_health_outbox_insert_failed")
        return _result(
            monitor_id, state, transition, sequence,
            queued=True, key=entry["idempotency_key"],
        )

    def pending(self, *, deadline, limit=20):
        """Return at most 100 unacknowledged events in deterministic order.

        Reads are intentionally at-least-once and do not reserve rows. Every
        consumer must use the supplied idempotency key and acknowledge only
        after its own sink confirms receipt.
        """
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("certificate_health_outbox_limit_invalid")
        if not callable(getattr(deadline, "remaining", None)):
            raise ValueError("certificate_health_deadline_required")
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def read():
                rows = connection.execute(PENDING_SQL, (limit,)).fetchall()
                if not isinstance(rows, (tuple, list)) or len(rows) > limit:
                    raise ValueError("certificate_health_outbox_result_invalid")
                entries, seen = [], set()
                for row in rows:
                    if not isinstance(row, (tuple, list)) or len(row) != 5:
                        raise ValueError("certificate_health_outbox_result_invalid")
                    entry = _make_entry(*row)
                    key = (entry["monitor"], entry["sequence"])
                    if key in seen:
                        raise ValueError("certificate_health_outbox_result_invalid")
                    seen.add(key)
                    entries.append(entry)
                return entries

            return run_read_transaction(connection, read, deadline=deadline)

    def acknowledge(self, entry, *, deadline, lease_token=None, generation=None):
        """Append a receipt; when leased, complete the current generation atomically."""
        key = entry_key(entry)
        if (lease_token is None) != (generation is None):
            raise ValueError("certificate_health_lease_incomplete")
        if lease_token is not None:
            try:
                canonical_token = str(uuid.UUID(lease_token))
            except (ValueError, TypeError, AttributeError):
                raise ValueError("certificate_health_lease_invalid") from None
            if (canonical_token != lease_token or type(generation) is not int
                    or not 1 <= generation <= 1_000_000):
                raise ValueError("certificate_health_lease_invalid")
        if not callable(getattr(deadline, "remaining", None)):
            raise ValueError("certificate_health_deadline_required")
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                if lease_token is not None:
                    completed = connection.execute(
                        LEASE_COMPLETE_SQL, key + (generation, lease_token),
                    ).fetchone()
                    if completed is None:
                        prior_completion = connection.execute(
                            LEASE_COMPLETE_EXISTS_SQL, key + (generation,),
                        ).fetchone()
                        if prior_completion == (1,):
                            return False
                        raise ValueError("certificate_health_lease_lost")
                else:
                    completed = connection.execute(
                        LEGACY_COMPLETE_SQL, key,
                    ).fetchone()
                    if completed is None:
                        prior_receipt = connection.execute(
                            ACK_EXISTS_SQL, key,
                        ).fetchone()
                        if prior_receipt == (1,):
                            return False
                        if prior_receipt is not None:
                            raise ValueError("certificate_health_receipt_result_invalid")
                        existing = connection.execute(
                            ENTRY_EXISTS_SQL, key,
                        ).fetchone()
                        if existing == (1,):
                            raise ValueError("certificate_health_lease_required")
                        if existing is not None:
                            raise ValueError("certificate_health_receipt_result_invalid")
                        raise ValueError("unknown_certificate_health_transition")
                row = connection.execute(ACK_SQL, key).fetchone()
                if row is not None:
                    if row != (entry["monitor"], entry["sequence"]):
                        raise ValueError("certificate_health_receipt_result_invalid")
                    return True
                prior = connection.execute(ACK_EXISTS_SQL, key).fetchone()
                if prior == (1,):
                    return False
                if prior is not None:
                    raise ValueError("certificate_health_receipt_result_invalid")
                raise ValueError("unknown_certificate_health_transition")

            return run_command_transaction(connection, write, deadline=deadline)
