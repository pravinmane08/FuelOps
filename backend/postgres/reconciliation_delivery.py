"""One-shot synthetic delivery consumer and idempotent database sink.

A confirmation is a durable fact in an isolated synthetic schema, not proof
of external routing, paging or production delivery. The consumer never
acknowledges before the sink confirms the exact stable outbox key.
"""
from postgres.reconciliation_outbox import entry_key
from postgres.transaction_retry import run_command_transaction

DELIVER_SQL = """
    INSERT INTO fuelops_correction_reconciliation_alert_delivery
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
DELIVER_EXISTS_SQL = """
    SELECT 1
      FROM fuelops_correction_reconciliation_alert_delivery AS d
      JOIN fuelops_correction_reconciliation_alert_claim AS c
        USING (outcome, window_seconds, window_start)
     WHERE d.outcome = %s AND d.window_seconds = %s AND d.window_start = %s
       AND c.threshold = %s
"""


class SyntheticReconciliationAlertSink:
    """Persist one idempotent confirmation for an exact outbox entry.

    The trusted scope supplies an idle READ COMMITTED connection in the
    isolated schema. True means a new committed confirmation; False means
    the same key and threshold were already confirmed. Unknown keys,
    mismatched thresholds and ambiguous commits are never confirmation.
    """

    def __init__(self, connection_scope):
        if not callable(connection_scope):
            raise ValueError("connection scope must be callable")
        self.connection_scope = connection_scope

    def deliver(self, entry, *, deadline):
        key = entry_key(entry)
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                row = connection.execute(DELIVER_SQL, key).fetchone()
                if row is not None:
                    if row != (entry["outcome"],):
                        raise ValueError("invalid reconciliation delivery result")
                    return True
                prior = connection.execute(DELIVER_EXISTS_SQL, key).fetchone()
                if prior == (1,):
                    return False
                if prior is not None:
                    raise ValueError("invalid reconciliation delivery result")
                raise ValueError("unknown reconciliation outbox entry")

            return run_command_transaction(connection, write, deadline=deadline)


class SyntheticReconciliationAlertConsumer:
    """Run one bounded, synchronous batch; never schedule or route it.

    Pending reads are not reservations. Concurrent consumers may see the same
    entry, so the sink and receipt must both be idempotent on its stable key.
    A sink failure, invalid confirmation, deadline expiry or ambiguous commit
    stops the batch without acknowledging that entry. Earlier completed entries
    remain completed. A later explicit invocation may redeliver to the
    idempotent sink before appending the receipt.
    """

    def __init__(self, outbox, sink):
        if (not callable(getattr(outbox, "pending", None)) or
                not callable(getattr(outbox, "acknowledge", None)) or
                not callable(getattr(sink, "deliver", None))):
            raise ValueError("outbox and sink must provide delivery boundaries")
        self.outbox = outbox
        self.sink = sink

    def run_once(self, *, deadline, limit=20):
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("delivery limit must be an integer from 1 to 100")
        deadline.remaining()
        entries = self.outbox.pending(deadline=deadline, limit=limit)
        if not isinstance(entries, list) or len(entries) > limit:
            raise ValueError("invalid reconciliation outbox result")
        new_confirmations = 0
        new_receipts = 0
        for entry in entries:
            # Validate before handing anything to the sink. Keep the receipt
            # input independent of any mutation by an injected synthetic sink.
            entry_key(entry)
            original = dict(entry)
            deadline.remaining()
            confirmed = self.sink.deliver(dict(original), deadline=deadline)
            if type(confirmed) is not bool:
                raise ValueError("invalid reconciliation delivery confirmation")
            deadline.remaining()
            acknowledged = self.outbox.acknowledge(original, deadline=deadline)
            if type(acknowledged) is not bool:
                raise ValueError("invalid reconciliation receipt result")
            new_confirmations += int(confirmed)
            new_receipts += int(acknowledged)
        return {
            "event": "correction_reconciliation_alert_delivery_batch",
            "observed": len(entries),
            "new_confirmations": new_confirmations,
            "new_receipts": new_receipts,
        }
