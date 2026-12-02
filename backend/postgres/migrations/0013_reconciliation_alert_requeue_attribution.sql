-- Persist verified reviewer attribution for new synthetic dead-letter requeues.
-- Existing rows remain explicitly unattributed; no identity is fabricated.
ALTER TABLE fuelops_correction_reconciliation_alert_requeue
    ADD COLUMN reviewer_tenant text,
    ADD COLUMN reviewer_actor text;

ALTER TABLE fuelops_correction_reconciliation_alert_requeue
    ADD CONSTRAINT fuelops_correction_alert_requeue_reviewer_check
    CHECK (
        (reviewer_tenant IS NULL AND reviewer_actor IS NULL)
        OR (
            reviewer_tenant IS NOT NULL
            AND reviewer_actor IS NOT NULL
            AND reviewer_tenant ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$'
            AND reviewer_actor ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$'
        )
    );

CREATE FUNCTION fuelops_require_reconciliation_alert_requeue_reviewer()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.reviewer_tenant IS NULL OR NEW.reviewer_actor IS NULL THEN
        RAISE EXCEPTION 'reconciliation alert requeue reviewer attribution required';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER fuelops_reconciliation_alert_requeue_reviewer_required
    BEFORE INSERT ON fuelops_correction_reconciliation_alert_requeue
    FOR EACH ROW EXECUTE FUNCTION fuelops_require_reconciliation_alert_requeue_reviewer();
