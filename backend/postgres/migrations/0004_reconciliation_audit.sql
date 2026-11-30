-- Synthetic append-only reconciliation evidence, not production audit retention.
CREATE TABLE fuelops_correction_reconciliation_audit (
    request_id text PRIMARY KEY CHECK (request_id ~ '^[0-9a-f]{32}$'),
    outcome text NOT NULL CHECK (outcome IN (
        'matched', 'conflict', 'not_observed', 'unavailable', 'non_fresh'
    )),
    observed_at timestamptz NOT NULL DEFAULT transaction_timestamp()
);
CREATE INDEX fuelops_reconciliation_audit_observed_at
    ON fuelops_correction_reconciliation_audit (observed_at);
CREATE TRIGGER fuelops_reconciliation_audit_immutable
    BEFORE UPDATE OR DELETE ON fuelops_correction_reconciliation_audit
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();
