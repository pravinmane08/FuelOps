"""Synthetic idempotent alert sink and one-shot delivery consumer.

A confirmation is a durable fact in an isolated synthetic schema, not proof
of external routing, paging or production delivery. The consumer never
acknowledges before the sink confirms the exact stable outbox key. When paired
with the provider transport and a PostgreSQL outbox it uses durable retry leases.
"""
from postgres.reconciliation_outbox import entry_key
from postgres.reconciliation_retry import (
    RETRYABLE_FAILURE_CODES, SyntheticReconciliationAlertRetryQueue,
)
from postgres.reconciliation_transport import ReconciliationAlertTransport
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
    """Run one bounded delivery batch, using durable leases when available.

    A PostgreSQL outbox paired with ReconciliationAlertTransport enables
    SKIP LOCKED leases, capped backoff and dead-letter state. Other sinks and
    lightweight in-memory test doubles retain the original pending/acknowledge
    contract. No background scheduler or correction-command replay is started.
    """

    def __init__(self, outbox, sink, retry_queue=None):
        if (not callable(getattr(outbox, "pending", None)) or
                not callable(getattr(outbox, "acknowledge", None)) or
                not callable(getattr(sink, "deliver", None))):
            raise ValueError("outbox and sink must provide delivery boundaries")
        if (retry_queue is None and isinstance(sink, ReconciliationAlertTransport)
                and callable(getattr(outbox, "connection_scope", None))):
            retry_queue = SyntheticReconciliationAlertRetryQueue(outbox.connection_scope)
        if retry_queue is not None and (
                not callable(getattr(retry_queue, "claim_due", None)) or
                not callable(getattr(retry_queue, "record_failure", None))):
            raise ValueError("retry queue must provide claim and failure boundaries")
        self.outbox = outbox
        self.sink = sink
        self.retry_queue = retry_queue

    def run_once(self, *, deadline, limit=20):
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("delivery limit must be an integer from 1 to 100")
        deadline.remaining()
        if self.retry_queue is not None:
            work = self.retry_queue.claim_due(deadline=deadline, limit=limit)
            if not isinstance(work, list) or len(work) > limit:
                raise ValueError("invalid reconciliation retry claim result")
        else:
            work = self.outbox.pending(deadline=deadline, limit=limit)
            if not isinstance(work, list) or len(work) > limit:
                raise ValueError("invalid reconciliation outbox result")

        new_confirmations = 0
        new_receipts = 0
        for item in work:
            lease_token = generation = attempt = None
            if self.retry_queue is not None:
                if not isinstance(item, dict) or set(item) != {
                        "entry", "lease_token", "generation", "attempt"}:
                    raise ValueError("invalid reconciliation retry claim result")
                entry = item["entry"]
                lease_token = item["lease_token"]
                generation = item["generation"]
                attempt = item["attempt"]
            else:
                entry = item
            entry_key(entry)
            original = dict(entry)
            deadline.remaining()
            try:
                confirmed = self.sink.deliver(dict(original), deadline=deadline)
            except Exception as exc:
                if self.retry_queue is not None:
                    failure_code = getattr(exc, "code", None)
                    if failure_code not in RETRYABLE_FAILURE_CODES and failure_code not in {
                            "alert_transport_unconfirmed", "alert_transport_failed",
                            "alert_rate_limited"}:
                        failure_code = "unclassified_failure"
                    try:
                        self.retry_queue.record_failure(
                            original, lease_token=lease_token,
                            generation=generation, attempt=attempt,
                            failure_code=failure_code, deadline=deadline,
                        )
                    except Exception:
                        # The lease expires and becomes reclaimable if durable
                        # failure recording itself cannot complete.
                        pass
                raise
            if type(confirmed) is not bool:
                raise ValueError("invalid reconciliation delivery confirmation")
            deadline.remaining()
            if self.retry_queue is not None:
                acknowledged = self.outbox.acknowledge(
                    original, deadline=deadline, lease_token=lease_token,
                    generation=generation,
                )
            else:
                acknowledged = self.outbox.acknowledge(original, deadline=deadline)
            if type(acknowledged) is not bool:
                raise ValueError("invalid reconciliation receipt result")
            new_confirmations += int(confirmed)
            new_receipts += int(acknowledged)
        return {
            "event": "correction_reconciliation_alert_delivery_batch",
            "observed": len(work),
            "new_confirmations": new_confirmations,
            "new_receipts": new_receipts,
        }
