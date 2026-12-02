"""Bounded synthetic review queue for fixed-policy routed alert evidence.

New markers include the verified reviewer identity supplied by the trusted
gateway. This is not an external paging acknowledgement or production policy.
"""
import re

from postgres.reconciliation_outbox import _entry, entry_key
from postgres.reconciliation_route import ROUTES
from postgres.transaction_retry import run_command_transaction, run_read_transaction

_EVENT = "correction_reconciliation_alert_review"
_REVIEWER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

PENDING_REVIEW_SQL = """
    SELECT r.outcome, r.window_seconds, r.window_start, c.threshold, r.route
      FROM fuelops_correction_alert_route AS r
      JOIN fuelops_correction_reconciliation_alert_claim AS c
        USING (outcome, window_seconds, window_start)
      LEFT JOIN fuelops_correction_alert_review AS v
        USING (outcome, window_seconds, window_start)
     WHERE v.outcome IS NULL
     ORDER BY r.window_start, r.window_seconds, r.outcome
     LIMIT %s
"""
REVIEW_SQL = """
    INSERT INTO fuelops_correction_alert_review
        (outcome, window_seconds, window_start, reviewer_tenant, reviewer_actor)
    SELECT r.outcome, r.window_seconds, r.window_start, %s, %s
      FROM fuelops_correction_alert_route AS r
      JOIN fuelops_correction_reconciliation_alert_claim AS c
        USING (outcome, window_seconds, window_start)
     WHERE r.outcome = %s AND r.window_seconds = %s AND r.window_start = %s
       AND c.threshold = %s AND r.route = %s
    ON CONFLICT (outcome, window_seconds, window_start) DO NOTHING
    RETURNING outcome
"""
REVIEW_EXISTS_SQL = """
    SELECT r.route, v.reviewer_tenant, v.reviewer_actor
      FROM fuelops_correction_alert_review AS v
      JOIN fuelops_correction_alert_route AS r
        USING (outcome, window_seconds, window_start)
      JOIN fuelops_correction_reconciliation_alert_claim AS c
        USING (outcome, window_seconds, window_start)
     WHERE v.outcome = %s AND v.window_seconds = %s AND v.window_start = %s
       AND c.threshold = %s
"""


def _review_entry(entry):
    """Validate a canonical routed outbox entry and return its database key."""
    if not isinstance(entry, dict) or "route" not in entry:
        raise ValueError("invalid reconciliation review entry")
    route = entry["route"]
    key = entry_key({name: value for name, value in entry.items() if name != "route"})
    if not isinstance(route, str) or ROUTES[key[0]] != route:
        raise ValueError("invalid reconciliation review entry")
    return (*key, route)


class SyntheticReconciliationAlertReview:
    """Read unreviewed route facts and append an explicit synthetic review.

    Reads are bounded, stable and non-reserving. Concurrent reviewers may see
    the same entry; review is idempotent on the canonical route/outbox key and
    the first verified reviewer attribution is immutable. No caller-selected
    route or request identity is accepted. An ambiguous commit is never
    replayed or called success.
    """

    def __init__(self, connection_scope):
        if not callable(connection_scope):
            raise ValueError("connection scope must be callable")
        self.connection_scope = connection_scope

    def pending(self, *, deadline, limit=20):
        """Return at most 100 unreviewed fixed-policy route entries."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("review limit must be an integer from 1 to 100")
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def read():
                rows = connection.execute(PENDING_REVIEW_SQL, (limit,)).fetchall()
                if len(rows) > limit:
                    raise ValueError("invalid reconciliation review result")
                entries, keys = [], set()
                for row in rows:
                    if not isinstance(row, (tuple, list)) or len(row) != 5:
                        raise ValueError("invalid reconciliation review result")
                    entry = _entry(row[0], row[1], row[2], row[3])
                    entry["route"] = row[4]
                    key = _review_entry(entry)
                    if key in keys:
                        raise ValueError("invalid reconciliation review result")
                    keys.add(key)
                    entries.append(entry)
                return entries

            return run_read_transaction(connection, read, deadline=deadline)

    def review(self, entry, *, deadline, reviewer_tenant, reviewer_actor):
        """Append one marker attributed to the verified reviewer.

        The caller must pass tenant and actor from the trusted verified
        principal, never from request data. An exact same-reviewer replay is
        a no-op. A different reviewer cannot replace the first attribution.
        Unknown/mismatched entries, invalid results and ambiguous commits fail
        closed. A marker is not proof that a person saw an alert externally.
        """
        key = _review_entry(entry)
        if (not isinstance(reviewer_tenant, str)
                or not _REVIEWER_ID.fullmatch(reviewer_tenant)
                or not isinstance(reviewer_actor, str)
                or not _REVIEWER_ID.fullmatch(reviewer_actor)):
            raise ValueError("verified reviewer identity is required")
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                row = connection.execute(
                    REVIEW_SQL, (reviewer_tenant, reviewer_actor, *key),
                ).fetchone()
                if row is not None:
                    if row != (entry["outcome"],):
                        raise ValueError("invalid reconciliation review result")
                    return True
                prior = connection.execute(REVIEW_EXISTS_SQL, key[:4]).fetchone()
                if prior == (entry["route"], reviewer_tenant, reviewer_actor):
                    return False
                # Rows written before attribution was introduced remain
                # explicitly unattributed; never invent or backfill an actor.
                if prior == (entry["route"], None, None):
                    return False
                if prior is not None:
                    raise ValueError("conflicting reconciliation review identity")
                raise ValueError("unknown reconciliation review entry")

            return run_command_transaction(connection, write, deadline=deadline)
