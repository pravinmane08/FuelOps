-- Persistent synthetic certificate-monitor inventory and bounded due-work leases.
-- Only opaque monitor handles and policy/lifecycle metadata are stored.
CREATE TABLE fuelops_certificate_monitor_inventory (
    monitor_id text PRIMARY KEY
        CHECK (monitor_id ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$'),
    inspection_kind text NOT NULL CHECK (inspection_kind IN (
        'server_tls', 'client_ca_bundle', 'client_certificate'
    )),
    interval_seconds integer NOT NULL CHECK (interval_seconds BETWEEN 30 AND 86400),
    retention_days integer NOT NULL CHECK (retention_days BETWEEN 1 AND 365),
    enabled boolean NOT NULL DEFAULT true,
    config_revision integer NOT NULL DEFAULT 1
        CHECK (config_revision BETWEEN 1 AND 1000000),
    claim_generation bigint NOT NULL DEFAULT 0
        CHECK (claim_generation BETWEEN 0 AND 1000000000),
    next_due_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    last_started_at timestamptz,
    last_finished_at timestamptz,
    lease_token uuid,
    lease_expires_at timestamptz,
    registered_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    disabled_at timestamptz,
    CHECK (enabled = (disabled_at IS NULL)),
    CHECK ((lease_token IS NULL) = (lease_expires_at IS NULL)),
    CHECK (lease_token IS NULL OR enabled)
);

CREATE INDEX fuelops_certificate_monitor_inventory_due_idx
    ON fuelops_certificate_monitor_inventory (next_due_at, monitor_id)
    WHERE enabled;

CREATE INDEX fuelops_certificate_monitor_inventory_lease_idx
    ON fuelops_certificate_monitor_inventory (lease_expires_at)
    WHERE lease_token IS NOT NULL;

CREATE TABLE fuelops_certificate_monitor_inventory_event (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    monitor_id text NOT NULL
        REFERENCES fuelops_certificate_monitor_inventory (monitor_id),
    action text NOT NULL CHECK (action IN (
        'registered', 'policy_updated', 'enabled', 'disabled',
        'claimed', 'lease_reclaimed', 'completed', 'retry_scheduled'
    )),
    config_revision integer NOT NULL CHECK (config_revision BETWEEN 1 AND 1000000),
    claim_generation bigint NOT NULL CHECK (claim_generation BETWEEN 0 AND 1000000000),
    retention_days integer NOT NULL CHECK (retention_days BETWEEN 1 AND 365),
    occurred_at timestamptz NOT NULL DEFAULT transaction_timestamp()
);

CREATE INDEX fuelops_certificate_monitor_inventory_event_monitor_idx
    ON fuelops_certificate_monitor_inventory_event
       (monitor_id, occurred_at, id);

CREATE FUNCTION fuelops_certificate_monitor_inventory_guard()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    policy_changed boolean;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'certificate monitor inventory cannot be deleted'
            USING ERRCODE = 'P0001';
    END IF;
    policy_changed :=
        NEW.inspection_kind IS DISTINCT FROM OLD.inspection_kind
        OR NEW.interval_seconds IS DISTINCT FROM OLD.interval_seconds
        OR NEW.retention_days IS DISTINCT FROM OLD.retention_days
        OR NEW.enabled IS DISTINCT FROM OLD.enabled;
    IF NEW.monitor_id IS DISTINCT FROM OLD.monitor_id
       OR NEW.registered_at IS DISTINCT FROM OLD.registered_at
       OR NEW.config_revision < OLD.config_revision
       OR NEW.config_revision > OLD.config_revision + 1
       OR NEW.claim_generation < OLD.claim_generation
       OR NEW.claim_generation > OLD.claim_generation + 1
       OR NEW.updated_at < OLD.updated_at
       OR (policy_changed AND NEW.config_revision <> OLD.config_revision + 1)
       OR (NOT policy_changed AND NEW.config_revision <> OLD.config_revision) THEN
        RAISE EXCEPTION 'certificate monitor inventory transition invalid'
            USING ERRCODE = 'P0001';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER fuelops_certificate_monitor_inventory_guard
    BEFORE UPDATE OR DELETE ON fuelops_certificate_monitor_inventory
    FOR EACH ROW EXECUTE FUNCTION fuelops_certificate_monitor_inventory_guard();

CREATE TRIGGER fuelops_certificate_monitor_inventory_event_immutable
    BEFORE UPDATE OR DELETE ON fuelops_certificate_monitor_inventory_event
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();
