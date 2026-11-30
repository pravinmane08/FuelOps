"""Synthetic append-only reconciliation evidence, not production audit retention."""
import re

from postgres.transaction_retry import run_command_transaction

_REQUEST_ID = re.compile(r"^[0-9a-f]{32}$")
_OUTCOMES = frozenset(("matched", "conflict", "not_observed", "unavailable", "non_fresh"))


class SyntheticReconciliationAudit:
    """Persist a bounded event in a separate, deadline-bound transaction.

    The gateway invokes this after command and observation leases have exited.
    Exact replay is harmless; conflicting outcomes for one request ID fail.
    No request data selects a connection, database or schema.
    """

    def __init__(self, connection_scope):
        if not callable(connection_scope):
            raise ValueError("connection scope must be callable")
        self.connection_scope = connection_scope

    @staticmethod
    def _validate(event):
        if not isinstance(event, dict) or set(event) != {
                "event", "request_id", "outcome"}:
            raise ValueError("invalid reconciliation audit event")
        if event["event"] != "correction_reconciliation":
            raise ValueError("invalid reconciliation audit event")
        request_id, outcome = event["request_id"], event["outcome"]
        if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
            raise ValueError("invalid reconciliation audit request ID")
        if not isinstance(outcome, str) or outcome not in _OUTCOMES:
            raise ValueError("invalid reconciliation audit outcome")
        return request_id, outcome

    def __call__(self, event, *, deadline):
        request_id, outcome = self._validate(event)
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def append():
                row = connection.execute(
                    """INSERT INTO fuelops_correction_reconciliation_audit
                       (request_id, outcome) VALUES (%s, %s)
                       ON CONFLICT (request_id) DO NOTHING
                       RETURNING outcome""",
                    (request_id, outcome),
                ).fetchone()
                if row is not None:
                    return True
                prior = connection.execute(
                    """SELECT outcome FROM fuelops_correction_reconciliation_audit
                       WHERE request_id = %s""",
                    (request_id,),
                ).fetchone()
                if prior != (outcome,):
                    raise ValueError("reconciliation audit outcome conflict")
                return False

            return run_command_transaction(connection, append, deadline=deadline)
