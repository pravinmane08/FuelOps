-- Synthetic route evidence only: no external destination, paging or policy.
-- The route must match the fixed outcome policy and a confirmed delivery.
CREATE TABLE fuelops_correction_alert_route (
    outcome text NOT NULL,
    window_seconds integer NOT NULL,
    window_start timestamptz NOT NULL,
    route text NOT NULL,
    routed_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    PRIMARY KEY (outcome, window_seconds, window_start),
    FOREIGN KEY (outcome, window_seconds, window_start)
        REFERENCES fuelops_correction_reconciliation_alert_delivery
            (outcome, window_seconds, window_start),
    CHECK (
        (outcome IN ('conflict', 'non_fresh') AND route = 'security_review')
        OR
        (outcome IN ('not_observed', 'unavailable') AND route = 'operations_review')
    )
);

CREATE TRIGGER fuelops_correction_alert_route_immutable
    BEFORE UPDATE OR DELETE ON fuelops_correction_alert_route
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();
