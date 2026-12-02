-- Synthetic durable handoff, not external delivery or production retention.
-- Existing claims are backfilled before the trigger is installed.
CREATE TABLE fuelops_correction_reconciliation_alert_outbox (
    outcome text NOT NULL,
    window_seconds integer NOT NULL,
    window_start timestamptz NOT NULL,
    enqueued_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    PRIMARY KEY (outcome, window_seconds, window_start),
    FOREIGN KEY (outcome, window_seconds, window_start)
        REFERENCES fuelops_correction_reconciliation_alert_claim
            (outcome, window_seconds, window_start)
);

INSERT INTO fuelops_correction_reconciliation_alert_outbox
    (outcome, window_seconds, window_start)
SELECT outcome, window_seconds, window_start
  FROM fuelops_correction_reconciliation_alert_claim;

CREATE FUNCTION fuelops_enqueue_reconciliation_alert_claim()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO fuelops_correction_reconciliation_alert_outbox
        (outcome, window_seconds, window_start)
    VALUES (NEW.outcome, NEW.window_seconds, NEW.window_start);
    RETURN NEW;
END;
$$;

-- The claim and handoff commit or roll back together, including when the
-- claimant loses its COMMIT acknowledgement.
CREATE TRIGGER fuelops_reconciliation_alert_claim_enqueue
    AFTER INSERT ON fuelops_correction_reconciliation_alert_claim
    FOR EACH ROW EXECUTE FUNCTION fuelops_enqueue_reconciliation_alert_claim();

CREATE TABLE fuelops_correction_reconciliation_alert_receipt (
    outcome text NOT NULL,
    window_seconds integer NOT NULL,
    window_start timestamptz NOT NULL,
    acknowledged_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    PRIMARY KEY (outcome, window_seconds, window_start),
    FOREIGN KEY (outcome, window_seconds, window_start)
        REFERENCES fuelops_correction_reconciliation_alert_outbox
            (outcome, window_seconds, window_start)
);

CREATE TRIGGER fuelops_reconciliation_alert_outbox_immutable
    BEFORE UPDATE OR DELETE ON fuelops_correction_reconciliation_alert_outbox
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();
CREATE TRIGGER fuelops_reconciliation_alert_receipt_immutable
    BEFORE UPDATE OR DELETE ON fuelops_correction_reconciliation_alert_receipt
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();
