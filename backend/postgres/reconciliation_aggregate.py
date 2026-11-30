"""Read-only cross-worker aggregation of synthetic reconciliation audit facts.

This is a bounded reference query over the append-only synthetic audit table,
not a production alert router, delivery guarantee or audit retention policy.
"""
import math

from postgres.transaction_retry import run_read_transaction

# Fixed order makes the output deterministic without retaining request data.
_ALERTABLE = ("conflict", "not_observed", "unavailable", "non_fresh")
AGGREGATE_SQL = """
    SELECT outcome, count(*)
      FROM fuelops_correction_reconciliation_audit
     WHERE observed_at >= transaction_timestamp() - (%s * interval '1 second')
       AND observed_at <= transaction_timestamp()
       AND outcome IN ('conflict', 'not_observed', 'unavailable', 'non_fresh')
     GROUP BY outcome
"""


class SyntheticReconciliationAggregate:
    """Observe a bounded database-time window on one trusted read lease.

    The audit sink can be shared by multiple workers. Only committed audit
    facts are counted; the result is a point-in-time observation, not a
    durable alert, deduplication record, paging decision or delivery receipt.
    Counts are saturated at the configured threshold before being returned.
    """

    def __init__(self, connection_scope, *, threshold=3, window_seconds=60):
        if not callable(connection_scope):
            raise ValueError("connection scope must be callable")
        if (isinstance(threshold, bool) or not isinstance(threshold, int)
                or not 1 <= threshold <= 1000):
            raise ValueError("threshold must be an integer from 1 to 1000")
        if (isinstance(window_seconds, bool)
                or not isinstance(window_seconds, (int, float))
                or not math.isfinite(window_seconds)
                or not 0 < window_seconds <= 3600):
            raise ValueError("window must be greater than 0 and at most 3600 seconds")
        self.connection_scope = connection_scope
        self.threshold = threshold
        self.window_seconds = window_seconds

    def alerts(self, *, deadline):
        """Return fixed, bounded alert candidates; never write or emit.

        The trusted configuration supplies the window and threshold. No
        request ID, tenant, station, actor, key or driver detail is selected
        or returned. The same request deadline bounds lease acquisition and
        the single read transaction.
        """
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def read():
                rows = connection.execute(
                    AGGREGATE_SQL, (self.window_seconds,),
                ).fetchall()
                counts = {}
                for row in rows:
                    if not isinstance(row, (tuple, list)) or len(row) != 2:
                        raise ValueError("invalid reconciliation aggregate")
                    outcome, count = row
                    if (outcome not in _ALERTABLE or outcome in counts
                            or isinstance(count, bool) or not isinstance(count, int)
                            or count < 1):
                        raise ValueError("invalid reconciliation aggregate")
                    counts[outcome] = count
                return [
                    {
                        "event": "correction_reconciliation_aggregate_alert",
                        "outcome": outcome,
                        "count": self.threshold,
                        "window_seconds": self.window_seconds,
                    }
                    for outcome in _ALERTABLE
                    if counts.get(outcome, 0) >= self.threshold
                ]

            return run_read_transaction(connection, read, deadline=deadline)
