-- Synthetic cross-worker alert claims, not delivery or production retention.
-- A claim is unique per adverse outcome and database-time tumbling window.
-- The threshold is evidence of the winning policy, not part of the key.
CREATE TABLE fuelops_correction_reconciliation_alert_claim (
    outcome text NOT NULL CHECK (outcome IN (
        'conflict', 'not_observed', 'unavailable', 'non_fresh'
    )),
    window_seconds integer NOT NULL CHECK (window_seconds BETWEEN 1 AND 3600),
    window_start timestamptz NOT NULL,
    threshold integer NOT NULL CHECK (threshold BETWEEN 1 AND 1000),
    claimed_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    PRIMARY KEY (outcome, window_seconds, window_start),
    CHECK (claimed_at >= window_start AND
           claimed_at < window_start + window_seconds * interval '1 second')
);
CREATE TRIGGER fuelops_reconciliation_alert_claim_immutable
    BEFORE UPDATE OR DELETE ON fuelops_correction_reconciliation_alert_claim
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();
