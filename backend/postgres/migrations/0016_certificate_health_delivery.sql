-- Durable leases, bounded retries and audited dead-letter recovery for
-- synthetic certificate-health transition delivery. No provider payload or
-- certificate material is persisted here.
CREATE TABLE fuelops_certificate_health_transition_retry_state (
    monitor_id text NOT NULL,
    sequence bigint NOT NULL,
    generation integer NOT NULL DEFAULT 1
        CHECK (generation BETWEEN 1 AND 1000000),
    attempt_count integer NOT NULL DEFAULT 0
        CHECK (attempt_count BETWEEN 0 AND 5),
    next_attempt_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    lease_token uuid,
    lease_expires_at timestamptz,
    last_failure_code text CHECK (last_failure_code IS NULL OR last_failure_code IN (
        'certificate_delivery_unavailable',
        'certificate_delivery_unconfirmed',
        'certificate_delivery_failed',
        'request_deadline_exceeded',
        'commit_outcome_unknown',
        'unclassified_failure',
        'worker_lease_expired'
    )),
    dead_lettered_at timestamptz,
    completed_at timestamptz,
    PRIMARY KEY (monitor_id, sequence),
    FOREIGN KEY (monitor_id, sequence)
        REFERENCES fuelops_certificate_health_transition_outbox (monitor_id, sequence),
    CHECK ((lease_token IS NULL) = (lease_expires_at IS NULL)),
    CHECK (dead_lettered_at IS NULL OR
           (lease_token IS NULL AND completed_at IS NULL)),
    CHECK (completed_at IS NULL OR
           (lease_token IS NULL AND dead_lettered_at IS NULL))
);

-- Preserve pre-existing pending and acknowledged certificate transitions.
INSERT INTO fuelops_certificate_health_transition_retry_state
    (monitor_id, sequence, completed_at)
SELECT o.monitor_id, o.sequence, r.acknowledged_at
  FROM fuelops_certificate_health_transition_outbox AS o
  LEFT JOIN fuelops_certificate_health_transition_receipt AS r
    USING (monitor_id, sequence);

CREATE FUNCTION fuelops_seed_certificate_health_retry_state()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO fuelops_certificate_health_transition_retry_state
        (monitor_id, sequence)
    VALUES (NEW.monitor_id, NEW.sequence);
    RETURN NEW;
END;
$$;

CREATE TRIGGER fuelops_certificate_health_retry_seed
    AFTER INSERT ON fuelops_certificate_health_transition_outbox
    FOR EACH ROW EXECUTE FUNCTION fuelops_seed_certificate_health_retry_state();

CREATE TABLE fuelops_certificate_health_transition_dead_letter (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    monitor_id text NOT NULL,
    sequence bigint NOT NULL,
    generation integer NOT NULL CHECK (generation BETWEEN 1 AND 1000000),
    attempt_count integer NOT NULL CHECK (attempt_count BETWEEN 1 AND 5),
    failure_code text NOT NULL CHECK (failure_code IN (
        'certificate_delivery_unavailable',
        'certificate_delivery_unconfirmed',
        'certificate_delivery_failed',
        'request_deadline_exceeded',
        'commit_outcome_unknown',
        'unclassified_failure',
        'worker_lease_expired'
    )),
    dead_lettered_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    UNIQUE (monitor_id, sequence, generation),
    FOREIGN KEY (monitor_id, sequence)
        REFERENCES fuelops_certificate_health_transition_outbox (monitor_id, sequence)
);

CREATE TABLE fuelops_certificate_health_transition_requeue (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    monitor_id text NOT NULL,
    sequence bigint NOT NULL,
    generation integer NOT NULL CHECK (generation BETWEEN 2 AND 1000000),
    reason_code text NOT NULL CHECK (reason_code IN (
        'provider_configuration_fixed',
        'operator_reviewed',
        'false_positive_rechecked'
    )),
    reviewer_tenant text NOT NULL
        CHECK (reviewer_tenant ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$'),
    reviewer_actor text NOT NULL
        CHECK (reviewer_actor ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$'),
    requeued_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    UNIQUE (monitor_id, sequence, generation),
    FOREIGN KEY (monitor_id, sequence)
        REFERENCES fuelops_certificate_health_transition_outbox (monitor_id, sequence)
);

CREATE INDEX fuelops_certificate_health_retry_due_idx
    ON fuelops_certificate_health_transition_retry_state
       (next_attempt_at, monitor_id, sequence)
    WHERE completed_at IS NULL AND dead_lettered_at IS NULL;

CREATE INDEX fuelops_certificate_health_retry_lease_idx
    ON fuelops_certificate_health_transition_retry_state (lease_expires_at)
    WHERE lease_token IS NOT NULL;

CREATE TRIGGER fuelops_certificate_health_dead_letter_immutable
    BEFORE UPDATE OR DELETE ON fuelops_certificate_health_transition_dead_letter
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();

CREATE TRIGGER fuelops_certificate_health_requeue_immutable
    BEFORE UPDATE OR DELETE ON fuelops_certificate_health_transition_requeue
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();

CREATE FUNCTION fuelops_certificate_health_retry_state_guard()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'certificate health retry state cannot be deleted'
            USING ERRCODE = 'P0001';
    END IF;
    IF NEW.monitor_id IS DISTINCT FROM OLD.monitor_id
       OR NEW.sequence IS DISTINCT FROM OLD.sequence
       OR NEW.generation < OLD.generation
       OR NEW.generation > OLD.generation + 1
       OR (NEW.generation = OLD.generation
           AND NEW.attempt_count < OLD.attempt_count)
       OR (NEW.generation = OLD.generation
           AND NEW.attempt_count > OLD.attempt_count + 1)
       OR (OLD.completed_at IS NOT NULL
           AND NEW.completed_at IS DISTINCT FROM OLD.completed_at)
       OR (OLD.dead_lettered_at IS NOT NULL
           AND NEW.generation = OLD.generation
           AND NEW.dead_lettered_at IS DISTINCT FROM OLD.dead_lettered_at) THEN
        RAISE EXCEPTION 'certificate health retry state transition invalid'
            USING ERRCODE = 'P0001';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER fuelops_certificate_health_retry_state_guard
    BEFORE UPDATE OR DELETE ON fuelops_certificate_health_transition_retry_state
    FOR EACH ROW EXECUTE FUNCTION fuelops_certificate_health_retry_state_guard();

CREATE FUNCTION fuelops_require_certificate_health_requeue()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.generation = OLD.generation + 1
       AND NOT EXISTS (
           SELECT 1
             FROM fuelops_certificate_health_transition_requeue AS q
            WHERE q.monitor_id = NEW.monitor_id
              AND q.sequence = NEW.sequence
              AND q.generation = NEW.generation
       ) THEN
        RAISE EXCEPTION 'certificate health requeue audit row required'
            USING ERRCODE = 'P0001';
    END IF;
    RETURN NEW;
END;
$$;

CREATE CONSTRAINT TRIGGER fuelops_certificate_health_requeue_required
    AFTER UPDATE ON fuelops_certificate_health_transition_retry_state
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION fuelops_require_certificate_health_requeue();
