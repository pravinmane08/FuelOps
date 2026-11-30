"""Explicit, bounded orchestration for synthetic reconciliation alerts.

This is a synchronous reference boundary, not a scheduler, external delivery
service or correction-command retry. Claims and outbox entries are durable;
a later explicit run may drain pending entries after a consumer failure.
"""


class SyntheticReconciliationAlertRun:
    """Claim qualifying outcomes, then drain one bounded pending batch.

    The same trusted deadline is passed to both boundaries. Claim failure or
    an ambiguous claim commit stops the run before consumption. A consumer
    failure does not undo committed claims; a later explicit invocation can
    drain their pending outbox entries even when it creates no new claims.
    Only bounded counts are returned, never claim keys or request identities.
    """

    def __init__(self, claims, consumer):
        if (not callable(getattr(claims, "claim", None)) or
                not callable(getattr(consumer, "run_once", None))):
            raise ValueError("claims and consumer must provide run boundaries")
        self.claims = claims
        self.consumer = consumer

    @staticmethod
    def _limit(limit):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("delivery limit must be an integer from 1 to 100")

    @staticmethod
    def _claim_count(claims):
        outcomes = set()
        policy = None
        if not isinstance(claims, list) or len(claims) > 4:
            raise ValueError("invalid reconciliation claim result")
        for claim in claims:
            if (not isinstance(claim, dict) or set(claim) != {
                    "event", "outcome", "count", "window_seconds"} or
                    claim["event"] != "correction_reconciliation_aggregate_alert_claim"):
                raise ValueError("invalid reconciliation claim result")
            outcome = claim["outcome"]
            count, window = claim["count"], claim["window_seconds"]
            if (outcome not in ("conflict", "not_observed", "unavailable", "non_fresh") or
                    outcome in outcomes or type(count) is not int or
                    not 1 <= count <= 1000 or type(window) is not int or
                    not 1 <= window <= 3600):
                raise ValueError("invalid reconciliation claim result")
            if policy is not None and policy != (count, window):
                raise ValueError("invalid reconciliation claim result")
            policy = (count, window)
            outcomes.add(outcome)
        return len(claims)

    @staticmethod
    def _batch_counts(batch, limit):
        if (not isinstance(batch, dict) or set(batch) != {
                "event", "observed", "new_confirmations", "new_receipts"} or
                batch["event"] != "correction_reconciliation_alert_delivery_batch"):
            raise ValueError("invalid reconciliation batch result")
        observed = batch["observed"]
        confirmations = batch["new_confirmations"]
        receipts = batch["new_receipts"]
        if (type(observed) is not int or not 0 <= observed <= limit or
                type(confirmations) is not int or not 0 <= confirmations <= observed or
                type(receipts) is not int or not 0 <= receipts <= observed):
            raise ValueError("invalid reconciliation batch result")
        return observed, confirmations, receipts

    def run_once(self, *, deadline, limit=20):
        """Run one explicit claim-and-consume pass under one deadline.

        The limit is checked before any claim side effect. Even when no new
        claims are returned, the consumer runs once to recover older pending
        entries. No scheduler, background loop or correction replay exists.
        """
        self._limit(limit)
        deadline.remaining()
        claims = self.claims.claim(deadline=deadline)
        new_claims = self._claim_count(claims)
        deadline.remaining()
        batch = self.consumer.run_once(deadline=deadline, limit=limit)
        observed, confirmations, receipts = self._batch_counts(batch, limit)
        return {
            "event": "correction_reconciliation_alert_run",
            "new_claims": new_claims,
            "observed": observed,
            "new_confirmations": confirmations,
            "new_receipts": receipts,
        }
