-- Attribute new synthetic review markers to the verified reviewer.
-- Existing rows remain NULL rather than receiving invented identities.
ALTER TABLE fuelops_correction_alert_review
    ADD COLUMN reviewer_tenant text,
    ADD COLUMN reviewer_actor text;

ALTER TABLE fuelops_correction_alert_review
    ADD CONSTRAINT fuelops_correction_alert_review_reviewer_check
    CHECK (
        (reviewer_tenant IS NULL AND reviewer_actor IS NULL)
        OR (
            reviewer_tenant IS NOT NULL
            AND reviewer_actor IS NOT NULL
            AND reviewer_tenant ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$'
            AND reviewer_actor ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$'
        )
    );
