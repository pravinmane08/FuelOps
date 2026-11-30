-- Synthetic idempotent sink confirmation, not external delivery or paging.
-- The stable outbox key is the sink's idempotency key.
CREATE TABLE fuelops_correction_reconciliation_alert_delivery (
    outcome text NOT NULL,
    window_seconds integer NOT NULL,
    window_start timestamptz NOT NULL,
    confirmed_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    PRIMARY KEY (outcome, window_seconds, window_start),
    FOREIGN KEY (outcome, window_seconds, window_start)
        REFERENCES fuelops_correction_reconciliation_alert_outbox
            (outcome, window_seconds, window_start)
);

CREATE TRIGGER fuelops_reconciliation_alert_delivery_immutable
    BEFORE UPDATE OR DELETE ON fuelops_correction_reconciliation_alert_delivery
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();
