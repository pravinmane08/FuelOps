-- Explicit synthetic review marker for an already routed alert. This is not
-- a production operator acknowledgement, paging receipt or access-control policy.
CREATE TABLE fuelops_correction_alert_review (
    outcome text NOT NULL,
    window_seconds integer NOT NULL,
    window_start timestamptz NOT NULL,
    reviewed_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    PRIMARY KEY (outcome, window_seconds, window_start),
    FOREIGN KEY (outcome, window_seconds, window_start)
        REFERENCES fuelops_correction_alert_route
            (outcome, window_seconds, window_start)
);

CREATE TRIGGER fuelops_correction_alert_review_immutable
    BEFORE UPDATE OR DELETE ON fuelops_correction_alert_review
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();
