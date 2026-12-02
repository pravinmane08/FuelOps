-- Synthetic durable certificate-health state and at-least-once transition handoff.
-- No certificate material, subject, serial, fingerprint or provider data is stored.
CREATE TABLE fuelops_certificate_health_monitor_state (
    monitor_id text PRIMARY KEY
        CHECK (monitor_id ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$'),
    state text NOT NULL CHECK (state IN ('healthy', 'warning', 'unhealthy')),
    sequence bigint NOT NULL CHECK (
        sequence >= 0 AND (state = 'healthy' OR sequence > 0)
    ),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp()
);

CREATE TABLE fuelops_certificate_health_transition_outbox (
    monitor_id text NOT NULL
        REFERENCES fuelops_certificate_health_monitor_state (monitor_id),
    sequence bigint NOT NULL CHECK (sequence > 0),
    transition text NOT NULL CHECK (transition IN ('alert', 'recovered')),
    state text NOT NULL CHECK (state IN ('healthy', 'warning', 'unhealthy')),
    idempotency_key text NOT NULL UNIQUE
        CHECK (idempotency_key ~ '^fuelops-cert-health-v1-[0-9a-f]{64}$'),
    enqueued_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    PRIMARY KEY (monitor_id, sequence),
    CHECK (
        (transition = 'alert' AND state IN ('warning', 'unhealthy'))
        OR (transition = 'recovered' AND state = 'healthy')
    )
);

CREATE INDEX fuelops_certificate_health_transition_pending_idx
    ON fuelops_certificate_health_transition_outbox
       (enqueued_at, monitor_id, sequence);

CREATE TABLE fuelops_certificate_health_transition_receipt (
    monitor_id text NOT NULL,
    sequence bigint NOT NULL,
    acknowledged_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    PRIMARY KEY (monitor_id, sequence),
    FOREIGN KEY (monitor_id, sequence)
        REFERENCES fuelops_certificate_health_transition_outbox (monitor_id, sequence)
);

CREATE FUNCTION fuelops_certificate_health_state_guard()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'certificate health monitor state cannot be deleted'
            USING ERRCODE = 'P0001';
    END IF;
    IF NEW.monitor_id IS DISTINCT FROM OLD.monitor_id
       OR NEW.state = OLD.state
       OR NEW.sequence <> OLD.sequence + 1
       OR NEW.updated_at < OLD.updated_at THEN
        RAISE EXCEPTION 'certificate health state transition invalid'
            USING ERRCODE = 'P0001';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER fuelops_certificate_health_state_guard
    BEFORE UPDATE OR DELETE ON fuelops_certificate_health_monitor_state
    FOR EACH ROW EXECUTE FUNCTION fuelops_certificate_health_state_guard();

CREATE FUNCTION fuelops_require_certificate_health_transition()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    expected_transition text;
BEGIN
    IF NEW.sequence = 0 THEN
        RETURN NEW;
    END IF;
    expected_transition := CASE
        WHEN NEW.state = 'healthy' THEN 'recovered'
        ELSE 'alert'
    END;
    IF NOT EXISTS (
        SELECT 1
          FROM fuelops_certificate_health_transition_outbox
         WHERE monitor_id = NEW.monitor_id
           AND sequence = NEW.sequence
           AND transition = expected_transition
           AND state = NEW.state
    ) THEN
        RAISE EXCEPTION 'certificate health transition outbox row required'
            USING ERRCODE = 'P0001';
    END IF;
    RETURN NEW;
END;
$$;

CREATE CONSTRAINT TRIGGER fuelops_certificate_health_state_outbox_required
    AFTER INSERT OR UPDATE ON fuelops_certificate_health_monitor_state
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION fuelops_require_certificate_health_transition();

CREATE FUNCTION fuelops_certificate_health_outbox_state_guard()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM fuelops_certificate_health_monitor_state
         WHERE monitor_id = NEW.monitor_id
           AND sequence = NEW.sequence
           AND state = NEW.state
    ) THEN
        RAISE EXCEPTION 'certificate health outbox state mismatch'
            USING ERRCODE = 'P0001';
    END IF;
    RETURN NEW;
END;
$$;

CREATE CONSTRAINT TRIGGER fuelops_certificate_health_outbox_state_required
    AFTER INSERT ON fuelops_certificate_health_transition_outbox
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION fuelops_certificate_health_outbox_state_guard();

CREATE TRIGGER fuelops_certificate_health_transition_outbox_immutable
    BEFORE UPDATE OR DELETE ON fuelops_certificate_health_transition_outbox
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();

CREATE TRIGGER fuelops_certificate_health_transition_receipt_immutable
    BEFORE UPDATE OR DELETE ON fuelops_certificate_health_transition_receipt
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();
