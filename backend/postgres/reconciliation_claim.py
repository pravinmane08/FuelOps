"""Synthetic cross-worker deduplication of reconciliation alert candidates.

A committed claim is not delivery, paging, a durable outbox or production
audit retention. It only prevents two workers from claiming the same fixed
database-time window/outcome. No request identity enters this boundary.
"""
from postgres.transaction_retry import run_command_transaction

# Keep output deterministic and bounded without retaining request data.
_ALERTABLE = ("conflict", "not_observed", "unavailable", "non_fresh")

CLAIM_SQL = """
    WITH config AS (
        SELECT %s::integer AS window_seconds, %s::integer AS threshold
    ), bounds AS (
        SELECT window_seconds, threshold,
               to_timestamp(
                   floor(extract(epoch FROM transaction_timestamp()) / window_seconds)
                   * window_seconds
               ) AS window_start
          FROM config
    ), candidates AS (
        SELECT a.outcome, b.window_seconds, b.window_start, b.threshold
          FROM fuelops_correction_reconciliation_audit AS a
          CROSS JOIN bounds AS b
         WHERE a.observed_at >= b.window_start
           AND a.observed_at <= transaction_timestamp()
           AND a.outcome IN ('conflict', 'not_observed', 'unavailable', 'non_fresh')
         GROUP BY a.outcome, b.window_seconds, b.window_start, b.threshold
        HAVING count(*) >= b.threshold
    ), claimed AS (
        INSERT INTO fuelops_correction_reconciliation_alert_claim
            (outcome, window_seconds, window_start, threshold)
        SELECT outcome, window_seconds, window_start, threshold
          FROM candidates
        ON CONFLICT (outcome, window_seconds, window_start) DO NOTHING
        RETURNING outcome
    )
    SELECT outcome FROM claimed
"""


class SyntheticReconciliationAlertClaims:
    """Atomically claim each qualifying outcome once per fixed DB window.

    The trusted scope supplies an idle READ COMMITTED connection in the
    isolated synthetic schema. The window is aligned to Unix-epoch multiples
    of the configured integer seconds, using PostgreSQL transaction time.
    Concurrent workers contend on the unique claim key; only the transaction
    that inserts a new claim returns it. A returned claim is not proof that
    any external sink received it. An ambiguous commit is never replayed here.
    """

    def __init__(self, connection_scope, *, threshold=3, window_seconds=60):
        if not callable(connection_scope):
            raise ValueError("connection scope must be callable")
        if (isinstance(threshold, bool) or not isinstance(threshold, int)
                or not 1 <= threshold <= 1000):
            raise ValueError("threshold must be an integer from 1 to 1000")
        if (isinstance(window_seconds, bool) or not isinstance(window_seconds, int)
                or not 1 <= window_seconds <= 3600):
            raise ValueError("window must be an integer from 1 to 3600 seconds")
        self.connection_scope = connection_scope
        self.threshold = threshold
        self.window_seconds = window_seconds

    def claim(self, *, deadline):
        """Return only newly committed claims; never emit or deliver them.

        The same request deadline bounds acquisition and the transaction.
        The SQL selects only fixed adverse outcomes and database time. No
        request ID, key, tenant, station, actor, amount or driver detail is
        selected or returned. A failed/ambiguous transaction is not a delivery
        receipt and is not retried by this boundary.
        """
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                rows = connection.execute(
                    CLAIM_SQL, (self.window_seconds, self.threshold),
                ).fetchall()
                outcomes = set()
                for row in rows:
                    if not isinstance(row, (tuple, list)) or len(row) != 1:
                        raise ValueError("invalid reconciliation alert claim")
                    outcome = row[0]
                    if (not isinstance(outcome, str) or outcome not in _ALERTABLE
                            or outcome in outcomes):
                        raise ValueError("invalid reconciliation alert claim")
                    outcomes.add(outcome)
                return [
                    {
                        "event": "correction_reconciliation_aggregate_alert_claim",
                        "outcome": outcome,
                        "count": self.threshold,
                        "window_seconds": self.window_seconds,
                    }
                    for outcome in _ALERTABLE if outcome in outcomes
                ]

            return run_command_transaction(connection, write, deadline=deadline)
