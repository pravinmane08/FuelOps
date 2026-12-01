-- Durable retry state for the synthetic reconciliation alert outbox.
-- This is an explicitly invoked worker queue, not a production scheduler.
CREATE TABLE fuelops_correction_reconciliation_alert_retry_state (
    outcome text NOT NULL,
    window_seconds integer NOT NULL,
    window_start timestamptz NOT NULL,
    generation integer NOT NULL DEFAULT 1 CHECK (generation BETWEEN 1 AND 1000000),
    attempt_count integer NOT NULL DEFAULT 0 CHECK (attempt_count BETWEEN 0 AND 5),
    next_attempt_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    lease_token uuid,
    lease_expires_at timestamptz,
    last_failure_code text CHECK (last_failure_code IS NULL OR last_failure_code IN (
        'alert_transport_unavailable',
        'alert_transport_unconfirmed',
        'alert_transport_failed',
        'alert_rate_limited',
        'request_deadline_exceeded',
        'commit_outcome_unknown',
        'unclassified_failure',
        'worker_lease_expired'
    )),
    dead_lettered_at timestamptz,
    completed_at timestamptz,
    PRIMARY KEY (outcome, window_seconds, window_start),
    FOREIGN KEY (outcome, window_seconds, window_start)
        REFERENCES fuelops_correction_reconciliation_alert_outbox
            (outcome, window_seconds, window_start),
    CHECK ((lease_token IS NULL) = (lease_expires_at IS NULL)),
    CHECK (dead_lettered_at IS NULL OR
           (lease_token IS NULL AND completed_at IS NULL)),
    CHECK (completed_at IS NULL OR
           (lease_token IS NULL AND dead_lettered_at IS NULL))
);

-- Preserve old outbox entries and their already-acknowledged state.
INSERT INTO fuelops_correction_reconciliation_alert_retry_state
    (outcome, window_seconds, window_start, completed_at)
SELECT o.outcome, o.window_seconds, o.window_start, r.acknowledged_at
  FROM fuelops_correction_reconciliation_alert_outbox AS o
  LEFT JOIN fuelops_correction_reconciliation_alert_receipt AS r
    USING (outcome, window_seconds, window_start);

CREATE FUNCTION fuelops_seed_reconciliation_alert_retry_state()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO fuelops_correction_reconciliation_alert_retry_state
        (outcome, window_seconds, window_start)
    VALUES (NEW.outcome, NEW.window_seconds, NEW.window_start);
    RETURN NEW;
END;
$$;

CREATE TRIGGER fuelops_reconciliation_alert_retry_seed
    AFTER INSERT ON fuelops_correction_reconciliation_alert_outbox
    FOR EACH ROW EXECUTE FUNCTION fuelops_seed_reconciliation_alert_retry_state();

CREATE TABLE fuelops_correction_reconciliation_alert_dead_letter (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    outcome text NOT NULL,
    window_seconds integer NOT NULL,
    window_start timestamptz NOT NULL,
    generation integer NOT NULL,
    attempt_count integer NOT NULL CHECK (attempt_count BETWEEN 1 AND 5),
    failure_code text NOT NULL CHECK (failure_code IN (
        'alert_transport_unavailable',
        'alert_transport_unconfirmed',
        'alert_transport_failed',
        'alert_rate_limited',
        'request_deadline_exceeded',
        'commit_outcome_unknown',
        'unclassified_failure',
        'worker_lease_expired'
    )),
    dead_lettered_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    UNIQUE (outcome, window_seconds, window_start, generation),
    FOREIGN KEY (outcome, window_seconds, window_start)
        REFERENCES fuelops_correction_reconciliation_alert_outbox
            (outcome, window_seconds, window_start)
);

CREATE TABLE fuelops_correction_reconciliation_alert_requeue (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    outcome text NOT NULL,
    window_seconds integer NOT NULL,
    window_start timestamptz NOT NULL,
    generation integer NOT NULL,
    reason_code text NOT NULL CHECK (reason_code IN (
        'provider_configuration_fixed',
        'operator_reviewed',
        'false_positive_rechecked'
    )),
    requeued_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    UNIQUE (outcome, window_seconds, window_start, generation),
    FOREIGN KEY (outcome, window_seconds, window_start)
        REFERENCES fuelops_correction_reconciliation_alert_outbox
            (outcome, window_seconds, window_start)
);

CREATE INDEX fuelops_reconciliation_alert_retry_due_idx
    ON fuelops_correction_reconciliation_alert_retry_state
        (next_attempt_at, window_start, window_seconds, outcome)
    WHERE completed_at IS NULL AND dead_lettered_at IS NULL;

CREATE INDEX fuelops_reconciliation_alert_retry_lease_idx
    ON fuelops_correction_reconciliation_alert_retry_state (lease_expires_at)
    WHERE lease_token IS NOT NULL;

CREATE TRIGGER fuelops_reconciliation_alert_dead_letter_immutable
    BEFORE UPDATE OR DELETE ON fuelops_correction_reconciliation_alert_dead_letter
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();

CREATE TRIGGER fuelops_reconciliation_alert_requeue_immutable
    BEFORE UPDATE OR DELETE ON fuelops_correction_reconciliation_alert_requeue
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();
