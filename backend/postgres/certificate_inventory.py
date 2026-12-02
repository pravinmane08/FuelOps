"""Persistent, secret-safe inventory for synthetic certificate monitors.

The host owns inspector construction and scheduler cadence. This module stores
only opaque monitor handles and bounded policy/lifecycle metadata; it never
stores certificate material, endpoints, identities or provider responses.
"""
import re
import uuid

from postgres.transaction_retry import run_command_transaction, run_read_transaction


_EVENT = "fuelops_certificate_monitor_inventory_v1"
_MONITOR_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_KINDS = frozenset({"server_tls", "client_ca_bundle", "client_certificate"})
_MAX_MONITORS = 128
_MAX_LIMIT = 100
_MAX_GENERATION = 1_000_000_000

_SELECT_ONE_SQL = """
    SELECT monitor_id, inspection_kind, interval_seconds, retention_days,
           enabled, config_revision, claim_generation, next_due_at,
           last_started_at, last_finished_at, lease_token::text,
           lease_expires_at, registered_at, updated_at, disabled_at
      FROM fuelops_certificate_monitor_inventory
     WHERE monitor_id = %s
"""

_REGISTER_SQL = """
    INSERT INTO fuelops_certificate_monitor_inventory
        (monitor_id, inspection_kind, interval_seconds, retention_days)
    VALUES (%s, %s, %s, %s)
    ON CONFLICT (monitor_id) DO NOTHING
    RETURNING monitor_id, inspection_kind, interval_seconds, retention_days,
              enabled, config_revision, claim_generation, next_due_at,
              last_started_at, last_finished_at, lease_token::text,
              lease_expires_at, registered_at, updated_at, disabled_at
"""

_UPDATE_POLICY_SQL = """
    UPDATE fuelops_certificate_monitor_inventory
       SET inspection_kind = %s,
           interval_seconds = %s,
           retention_days = %s,
           config_revision = config_revision + 1,
           next_due_at = transaction_timestamp(),
           updated_at = GREATEST(transaction_timestamp(), updated_at)
     WHERE monitor_id = %s
    RETURNING monitor_id, inspection_kind, interval_seconds, retention_days,
              enabled, config_revision, claim_generation, next_due_at,
              last_started_at, last_finished_at, lease_token::text,
              lease_expires_at, registered_at, updated_at, disabled_at
"""

_SET_ENABLED_SQL = """
    UPDATE fuelops_certificate_monitor_inventory
       SET enabled = %s,
           disabled_at = CASE WHEN %s
                              THEN NULL ELSE transaction_timestamp() END,
           config_revision = config_revision + 1,
           claim_generation = claim_generation + 1,
           lease_token = NULL,
           lease_expires_at = NULL,
           next_due_at = CASE WHEN %s
                              THEN transaction_timestamp() ELSE next_due_at END,
           updated_at = GREATEST(transaction_timestamp(), updated_at)
     WHERE monitor_id = %s
    RETURNING monitor_id, inspection_kind, interval_seconds, retention_days,
              enabled, config_revision, claim_generation, next_due_at,
              last_started_at, last_finished_at, lease_token::text,
              lease_expires_at, registered_at, updated_at, disabled_at
"""

_CLAIM_DUE_SQL = """
    WITH candidates AS (
        SELECT monitor_id, lease_token
          FROM fuelops_certificate_monitor_inventory
         WHERE enabled
           AND next_due_at <= transaction_timestamp()
           AND (lease_token IS NULL OR
                lease_expires_at <= transaction_timestamp())
         ORDER BY next_due_at, monitor_id
         LIMIT %s
         FOR UPDATE SKIP LOCKED
    ),
    claimed AS (
        UPDATE fuelops_certificate_monitor_inventory AS inventory
           SET lease_token = gen_random_uuid(),
               lease_expires_at = transaction_timestamp() +
                                  (%s * interval '1 second'),
               claim_generation = inventory.claim_generation + 1,
               last_started_at = transaction_timestamp(),
               updated_at = GREATEST(transaction_timestamp(), inventory.updated_at)
          FROM candidates
         WHERE inventory.monitor_id = candidates.monitor_id
        RETURNING inventory.monitor_id, inventory.inspection_kind,
                  inventory.interval_seconds, inventory.retention_days,
                  inventory.config_revision, inventory.claim_generation,
                  inventory.lease_token::text, inventory.lease_expires_at,
                  inventory.next_due_at, candidates.lease_token AS prior_lease
    )
    SELECT monitor_id, inspection_kind, interval_seconds, retention_days,
           config_revision, claim_generation, lease_token, lease_expires_at,
           next_due_at, prior_lease::text
      FROM claimed
     ORDER BY next_due_at, monitor_id
"""

_COMPLETE_SQL = """
    UPDATE fuelops_certificate_monitor_inventory
       SET lease_token = NULL,
           lease_expires_at = NULL,
           last_finished_at = transaction_timestamp(),
           next_due_at = transaction_timestamp() +
               CASE WHEN %s
                    THEN interval_seconds * interval '1 second'
                    ELSE (%s * interval '1 second') END,
           updated_at = GREATEST(transaction_timestamp(), updated_at)
     WHERE monitor_id = %s
       AND enabled
       AND lease_token = %s::uuid
       AND claim_generation = %s
       AND lease_expires_at > transaction_timestamp()
    RETURNING monitor_id, inspection_kind, interval_seconds, retention_days,
              enabled, config_revision, claim_generation, next_due_at,
              last_started_at, last_finished_at, lease_token::text,
              lease_expires_at, registered_at, updated_at, disabled_at
"""

_LIST_SQL = """
    SELECT monitor_id, inspection_kind, interval_seconds, retention_days,
           enabled, config_revision, claim_generation, next_due_at,
           last_started_at, last_finished_at, lease_token::text,
           lease_expires_at, registered_at, updated_at, disabled_at
      FROM fuelops_certificate_monitor_inventory
     WHERE (%s OR enabled)
     ORDER BY monitor_id
     LIMIT %s
"""

_LOCK_INVENTORY_SQL = (
    "LOCK TABLE fuelops_certificate_monitor_inventory IN SHARE ROW EXCLUSIVE MODE"
)
_COUNT_ACTIVE_SQL = (
    "SELECT count(*) FROM fuelops_certificate_monitor_inventory WHERE enabled"
)

_INSERT_EVENT_SQL = """
    INSERT INTO fuelops_certificate_monitor_inventory_event
        (monitor_id, action, config_revision, claim_generation, retention_days)
    VALUES (%s, %s, %s, %s, %s)
"""


def _valid_monitor_id(value):
    return isinstance(value, str) and _MONITOR_ID.fullmatch(value) is not None


def _valid_deadline(deadline):
    if not callable(getattr(deadline, "remaining", None)):
        raise ValueError("certificate_inventory_deadline_required")
    deadline.remaining()


def _valid_policy(inspection_kind, interval_seconds, retention_days):
    if not isinstance(inspection_kind, str) or inspection_kind not in _KINDS:
        raise ValueError("certificate_inventory_kind_invalid")
    if (type(interval_seconds) is not int
            or not 30 <= interval_seconds <= 86400):
        raise ValueError("certificate_inventory_interval_invalid")
    if type(retention_days) is not int or not 1 <= retention_days <= 365:
        raise ValueError("certificate_inventory_retention_invalid")


def _valid_token(value):
    if not isinstance(value, str):
        return False
    try:
        return str(uuid.UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def _snapshot(row, status):
    return {
        "event": _EVENT,
        "status": status,
        "monitor_id": row[0],
        "inspection_kind": row[1],
        "interval_seconds": row[2],
        "retention_days": row[3],
        "enabled": row[4],
        "config_revision": row[5],
        "claim_generation": row[6],
        "next_due_at": row[7],
        "last_started_at": row[8],
        "last_finished_at": row[9],
        "lease_active": row[10] is not None,
        "registered_at": row[12],
        "updated_at": row[13],
        "disabled_at": row[14],
    }


def _record_event(connection, row, action):
    connection.execute(
        _INSERT_EVENT_SQL,
        (row[0], action, row[5], row[6], row[3]),
    )


class SyntheticCertificateMonitorInventory:
    """Persist bounded monitor policy and due-work leases in PostgreSQL.

    monitor_id must be a random opaque handle, not a certificate identity,
    hostname, station, tenant, actor or endpoint. Retention days are policy
    metadata for the host; this module never deletes audit or certificate data.
    connection_scope must provide an idle READ COMMITTED connection lease.
    """

    def __init__(self, connection_scope, *, max_monitors=128):
        if not callable(connection_scope):
            raise ValueError("certificate_inventory_connection_scope_required")
        if type(max_monitors) is not int or not 1 <= max_monitors <= _MAX_MONITORS:
            raise ValueError("certificate_inventory_max_monitors_invalid")
        self.connection_scope = connection_scope
        self.max_monitors = max_monitors

    def register(self, monitor_id, inspection_kind, *, interval_seconds=300,
                 retention_days=90, deadline):
        """Register a new opaque monitor; exact duplicate registration is idempotent."""
        if not _valid_monitor_id(monitor_id):
            raise ValueError("certificate_inventory_monitor_id_invalid")
        _valid_policy(inspection_kind, interval_seconds, retention_days)
        _valid_deadline(deadline)
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                # Serialize registrations and re-enables so the active inventory
                # cap is global across concurrent host instances.
                connection.execute(_LOCK_INVENTORY_SQL)
                existing = connection.execute(
                    _SELECT_ONE_SQL + " FOR UPDATE", (monitor_id,),
                ).fetchone()
                if existing is not None:
                    if (existing[1], existing[2], existing[3], existing[4]) == (
                        inspection_kind, interval_seconds, retention_days, True,
                    ):
                        return _snapshot(existing, "unchanged")
                    raise ValueError("certificate_inventory_monitor_conflict")
                count_row = connection.execute(_COUNT_ACTIVE_SQL).fetchone()
                if (not count_row or type(count_row[0]) is not int
                        or count_row[0] >= self.max_monitors):
                    raise ValueError("certificate_inventory_active_limit")
                row = connection.execute(
                    _REGISTER_SQL,
                    (monitor_id, inspection_kind, interval_seconds, retention_days),
                ).fetchone()
                if row is None:
                    raise ValueError("certificate_inventory_register_result_invalid")
                _record_event(connection, row, "registered")
                return _snapshot(row, "registered")
            return run_command_transaction(connection, write, deadline=deadline)

    def update_policy(self, monitor_id, inspection_kind, *, interval_seconds,
                      retention_days, deadline):
        """Change policy only while no worker owns a lease."""
        if not _valid_monitor_id(monitor_id):
            raise ValueError("certificate_inventory_monitor_id_invalid")
        _valid_policy(inspection_kind, interval_seconds, retention_days)
        _valid_deadline(deadline)
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                current = connection.execute(
                    _SELECT_ONE_SQL + " FOR UPDATE", (monitor_id,),
                ).fetchone()
                if current is None:
                    return {"event": _EVENT, "status": "not_found"}
                if current[10] is not None:
                    raise ValueError("certificate_inventory_monitor_leased")
                if (current[1], current[2], current[3]) == (
                    inspection_kind, interval_seconds, retention_days,
                ):
                    return _snapshot(current, "unchanged")
                row = connection.execute(
                    _UPDATE_POLICY_SQL,
                    (inspection_kind, interval_seconds, retention_days, monitor_id),
                ).fetchone()
                if row is None:
                    raise ValueError("certificate_inventory_update_result_invalid")
                _record_event(connection, row, "policy_updated")
                return _snapshot(row, "updated")
            return run_command_transaction(connection, write, deadline=deadline)

    def set_enabled(self, monitor_id, enabled, *, deadline):
        """Disable or re-enable a monitor; any existing lease is invalidated."""
        if not _valid_monitor_id(monitor_id):
            raise ValueError("certificate_inventory_monitor_id_invalid")
        if type(enabled) is not bool:
            raise ValueError("certificate_inventory_enabled_invalid")
        _valid_deadline(deadline)
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                connection.execute(_LOCK_INVENTORY_SQL)
                current = connection.execute(
                    _SELECT_ONE_SQL + " FOR UPDATE", (monitor_id,),
                ).fetchone()
                if current is None:
                    return {"event": _EVENT, "status": "not_found"}
                if current[4] is enabled:
                    return _snapshot(current, "unchanged")
                if enabled:
                    count_row = connection.execute(_COUNT_ACTIVE_SQL).fetchone()
                    if (not count_row or type(count_row[0]) is not int
                            or count_row[0] >= self.max_monitors):
                        raise ValueError("certificate_inventory_active_limit")
                row = connection.execute(
                    _SET_ENABLED_SQL, (enabled, enabled, enabled, monitor_id),
                ).fetchone()
                if row is None:
                    raise ValueError("certificate_inventory_enable_result_invalid")
                _record_event(connection, row, "enabled" if enabled else "disabled")
                return _snapshot(row, "enabled" if enabled else "disabled")
            return run_command_transaction(connection, write, deadline=deadline)

    def claim_due(self, *, deadline, limit=20, lease_seconds=60):
        """Lease due monitors using SKIP LOCKED; no scheduler is started."""
        if type(limit) is not int or not 1 <= limit <= min(self.max_monitors, _MAX_LIMIT):
            raise ValueError("certificate_inventory_limit_invalid")
        if type(lease_seconds) is not int or not 5 <= lease_seconds <= 600:
            raise ValueError("certificate_inventory_lease_invalid")
        _valid_deadline(deadline)
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                rows = connection.execute(
                    _CLAIM_DUE_SQL, (limit, lease_seconds),
                ).fetchall()
                if not isinstance(rows, (tuple, list)) or len(rows) > limit:
                    raise ValueError("certificate_inventory_claim_result_invalid")
                claimed = []
                for row in rows:
                    if (not isinstance(row, (tuple, list)) or len(row) != 10
                            or not _valid_monitor_id(row[0])
                            or type(row[5]) is not int
                            or not 1 <= row[5] <= _MAX_GENERATION
                            or not _valid_token(row[6])):
                        raise ValueError("certificate_inventory_claim_result_invalid")
                    action = "lease_reclaimed" if row[9] is not None else "claimed"
                    connection.execute(
                        _INSERT_EVENT_SQL,
                        (row[0], action, row[4], row[5], row[3]),
                    )
                    claimed.append({
                        "event": _EVENT,
                        "monitor_id": row[0],
                        "inspection_kind": row[1],
                        "interval_seconds": row[2],
                        "retention_days": row[3],
                        "config_revision": row[4],
                        "generation": row[5],
                        "lease_token": row[6],
                        "lease_expires_at": row[7],
                        "next_due_at": row[8],
                    })
                return claimed
            return run_command_transaction(connection, write, deadline=deadline)

    def complete(self, monitor_id, lease_token, generation, *, succeeded,
                 deadline, retry_after_seconds=None):
        """Complete a valid lease or schedule one bounded retry."""
        if not _valid_monitor_id(monitor_id):
            raise ValueError("certificate_inventory_monitor_id_invalid")
        if not _valid_token(lease_token):
            raise ValueError("certificate_inventory_lease_token_invalid")
        if type(generation) is not int or not 1 <= generation <= _MAX_GENERATION:
            raise ValueError("certificate_inventory_generation_invalid")
        if type(succeeded) is not bool:
            raise ValueError("certificate_inventory_success_invalid")
        if succeeded:
            if retry_after_seconds is not None:
                raise ValueError("certificate_inventory_retry_invalid")
            retry_after = 0
        else:
            if (type(retry_after_seconds) is not int
                    or not 1 <= retry_after_seconds <= 3600):
                raise ValueError("certificate_inventory_retry_invalid")
            retry_after = retry_after_seconds
        _valid_deadline(deadline)
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                row = connection.execute(
                    _COMPLETE_SQL,
                    (succeeded, retry_after, monitor_id, lease_token, generation),
                ).fetchone()
                if row is None:
                    return {
                        "event": _EVENT, "status": "lease_lost",
                        "monitor_id": monitor_id, "generation": generation,
                    }
                status = "completed" if succeeded else "retry_scheduled"
                _record_event(connection, row, status)
                return {
                    "event": _EVENT, "status": status,
                    "monitor_id": row[0], "generation": row[6],
                    "next_due_at": row[7], "retention_days": row[3],
                }
            return run_command_transaction(connection, write, deadline=deadline)

    def list_inventory(self, *, deadline, limit=100, include_disabled=False):
        """Read bounded policy/lifecycle metadata without lease tokens or certificates."""
        if type(limit) is not int or not 1 <= limit <= _MAX_LIMIT:
            raise ValueError("certificate_inventory_limit_invalid")
        if type(include_disabled) is not bool:
            raise ValueError("certificate_inventory_include_disabled_invalid")
        _valid_deadline(deadline)
        with self.connection_scope(deadline=deadline) as connection:
            def read():
                rows = connection.execute(
                    _LIST_SQL, (include_disabled, limit),
                ).fetchall()
                if not isinstance(rows, (tuple, list)) or len(rows) > limit:
                    raise ValueError("certificate_inventory_list_result_invalid")
                return [_snapshot(row, "listed") for row in rows]
            return run_read_transaction(connection, read, deadline=deadline)
