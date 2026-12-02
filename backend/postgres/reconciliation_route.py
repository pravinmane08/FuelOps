"""Synthetic, fixed-policy alert routing evidence; never external paging.

The delivery confirmation is committed before the route fact. The route
uses only an allowlisted outcome and trusted code policy, never caller input.
A route fact is not an external delivery or a production routing decision.
"""
from postgres.reconciliation_outbox import entry_key
from postgres.transaction_retry import run_command_transaction

# This is a deliberately fixed synthetic policy, not a configurable production
# routing or escalation policy. No destination address or caller data enters it.
ROUTES = {
    "conflict": "security_review",
    "non_fresh": "security_review",
    "not_observed": "operations_review",
    "unavailable": "operations_review",
}

ROUTE_SQL = """
    INSERT INTO fuelops_correction_alert_route
        (outcome, window_seconds, window_start, route)
    SELECT d.outcome, d.window_seconds, d.window_start, %s
      FROM fuelops_correction_reconciliation_alert_delivery AS d
      JOIN fuelops_correction_reconciliation_alert_claim AS c
        USING (outcome, window_seconds, window_start)
     WHERE d.outcome = %s AND d.window_seconds = %s AND d.window_start = %s
       AND c.threshold = %s
    ON CONFLICT (outcome, window_seconds, window_start) DO NOTHING
    RETURNING route
"""
ROUTE_EXISTS_SQL = """
    SELECT r.route
      FROM fuelops_correction_alert_route AS r
      JOIN fuelops_correction_reconciliation_alert_claim AS c
        USING (outcome, window_seconds, window_start)
     WHERE r.outcome = %s AND r.window_seconds = %s AND r.window_start = %s
       AND c.threshold = %s
"""


class SyntheticReconciliationAlertRouteSink:
    """Confirm one fixed synthetic route after the durable sink confirmation.

    The injected delivery sink must confirm the same canonical entry first.
    A separate deadline-bound transaction records the route. A failure or
    ambiguous commit is not confirmation and must not permit an outbox receipt.
    Repeated/concurrent calls reuse the same delivery and route facts.
    """

    def __init__(self, connection_scope, delivery_sink):
        if (not callable(connection_scope) or
                not callable(getattr(delivery_sink, "deliver", None))):
            raise ValueError("connection scope and delivery sink are required")
        self.connection_scope = connection_scope
        self.delivery_sink = delivery_sink

    def deliver(self, entry, *, deadline):
        key = entry_key(entry)
        route = ROUTES[entry["outcome"]]
        deadline.remaining()
        delivered = self.delivery_sink.deliver(dict(entry), deadline=deadline)
        if type(delivered) is not bool:
            raise ValueError("invalid reconciliation delivery confirmation")
        deadline.remaining()
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                row = connection.execute(ROUTE_SQL, (route, *key)).fetchone()
                if row is not None:
                    if row != (route,):
                        raise ValueError("invalid reconciliation route result")
                    return True
                prior = connection.execute(ROUTE_EXISTS_SQL, key).fetchone()
                if prior == (route,):
                    return False
                if prior is not None:
                    raise ValueError("conflicting reconciliation route")
                raise ValueError("unknown reconciliation delivery")

            return run_command_transaction(connection, write, deadline=deadline)
