-- Durable public-key catalog for synthetic Ed25519 backup manifests.
-- Private signing keys remain caller-owned and are never stored in PostgreSQL.
CREATE TABLE fuelops_backup_signing_key (
    key_id text PRIMARY KEY
        CHECK (key_id ~ '^signing-key-[a-z0-9][a-z0-9-]{0,47}$'),
    public_key bytea NOT NULL CHECK (octet_length(public_key) = 32),
    fingerprint_sha256 text NOT NULL UNIQUE
        CHECK (fingerprint_sha256 ~ '^[0-9a-f]{64}$'),
    status text NOT NULL DEFAULT 'staged'
        CHECK (status IN ('staged', 'active', 'verify_only', 'revoked')),
    revision integer NOT NULL DEFAULT 1 CHECK (revision BETWEEN 1 AND 1000000),
    registered_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    activated_at timestamptz,
    revoked_at timestamptz,
    revocation_reason_code text
        CHECK (revocation_reason_code IN ('retired', 'key_compromised')),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    CHECK ((status = 'revoked') = (revoked_at IS NOT NULL)),
    CHECK ((status = 'revoked') = (revocation_reason_code IS NOT NULL)),
    CHECK (status NOT IN ('active', 'verify_only') OR activated_at IS NOT NULL),
    CHECK (status <> 'staged' OR activated_at IS NULL)
);

CREATE UNIQUE INDEX fuelops_backup_signing_key_one_active_idx
    ON fuelops_backup_signing_key (status)
    WHERE status = 'active';

CREATE INDEX fuelops_backup_signing_key_status_idx
    ON fuelops_backup_signing_key (status, key_id);

CREATE TABLE fuelops_backup_signing_key_event (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    key_id text NOT NULL
        REFERENCES fuelops_backup_signing_key (key_id),
    action text NOT NULL CHECK (action IN (
        'registered', 'activated', 'demoted', 'retired', 'compromised'
    )),
    from_status text CHECK (
        from_status IN ('staged', 'active', 'verify_only', 'revoked')
    ),
    to_status text NOT NULL
        CHECK (to_status IN ('staged', 'active', 'verify_only', 'revoked')),
    revision integer NOT NULL CHECK (revision BETWEEN 1 AND 1000000),
    reason_code text CHECK (reason_code IN ('retired', 'key_compromised')),
    occurred_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    UNIQUE (key_id, revision),
    CHECK (
        (action = 'registered' AND from_status IS NULL
            AND to_status = 'staged' AND revision = 1 AND reason_code IS NULL)
        OR
        (action = 'activated' AND from_status IN ('staged', 'verify_only')
            AND to_status = 'active' AND reason_code IS NULL)
        OR
        (action = 'demoted' AND from_status = 'active'
            AND to_status = 'verify_only' AND reason_code IS NULL)
        OR
        (action = 'retired' AND from_status = 'verify_only'
            AND to_status = 'revoked' AND reason_code = 'retired')
        OR
        (action = 'compromised'
            AND from_status IN ('staged', 'active', 'verify_only')
            AND to_status = 'revoked' AND reason_code = 'key_compromised')
    )
);

CREATE INDEX fuelops_backup_signing_key_event_key_idx
    ON fuelops_backup_signing_key_event (key_id, occurred_at, event_id);

CREATE TABLE fuelops_backup_manifest_key_reference (
    backup_id text PRIMARY KEY
        CHECK (backup_id ~ '^backup-[a-z0-9][a-z0-9-]{0,47}$'),
    key_id text NOT NULL
        REFERENCES fuelops_backup_signing_key (key_id),
    manifest_sha256 text NOT NULL
        CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
    artifact_sha256 text NOT NULL
        CHECK (artifact_sha256 ~ '^[0-9a-f]{64}$'),
    retained_until timestamptz NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    released_at timestamptz,
    release_reason_code text CHECK (release_reason_code = 'archive_absent'),
    revision smallint NOT NULL DEFAULT 1 CHECK (revision IN (1, 2)),
    CHECK ((released_at IS NULL) = (release_reason_code IS NULL)),
    CHECK (
        (released_at IS NULL AND revision = 1)
        OR (released_at IS NOT NULL AND revision = 2)
    )
);

CREATE INDEX fuelops_backup_manifest_key_reference_key_idx
    ON fuelops_backup_manifest_key_reference (key_id, released_at, backup_id);

CREATE TABLE fuelops_backup_manifest_key_reference_event (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    backup_id text NOT NULL
        REFERENCES fuelops_backup_manifest_key_reference (backup_id),
    key_id text NOT NULL
        REFERENCES fuelops_backup_signing_key (key_id),
    action text NOT NULL CHECK (action IN ('recorded', 'released')),
    revision smallint NOT NULL CHECK (revision IN (1, 2)),
    reason_code text CHECK (reason_code = 'archive_absent'),
    occurred_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    UNIQUE (backup_id, revision),
    CHECK (
        (action = 'recorded' AND revision = 1 AND reason_code IS NULL)
        OR (action = 'released' AND revision = 2 AND reason_code = 'archive_absent')
    )
);

CREATE INDEX fuelops_backup_manifest_key_reference_event_key_idx
    ON fuelops_backup_manifest_key_reference_event (key_id, occurred_at, event_id);

CREATE FUNCTION fuelops_backup_signing_key_guard()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'backup signing key catalog cannot be deleted'
            USING ERRCODE = 'P0001';
    END IF;

    IF NEW.key_id IS DISTINCT FROM OLD.key_id
       OR NEW.public_key IS DISTINCT FROM OLD.public_key
       OR NEW.fingerprint_sha256 IS DISTINCT FROM OLD.fingerprint_sha256
       OR NEW.registered_at IS DISTINCT FROM OLD.registered_at
       OR NEW.updated_at < OLD.updated_at THEN
        RAISE EXCEPTION 'backup signing key identity is immutable'
            USING ERRCODE = 'P0001';
    END IF;

    IF NEW.status = OLD.status THEN
        IF NEW.revision <> OLD.revision
           OR NEW.activated_at IS DISTINCT FROM OLD.activated_at
           OR NEW.revoked_at IS DISTINCT FROM OLD.revoked_at
           OR NEW.revocation_reason_code IS DISTINCT FROM OLD.revocation_reason_code THEN
            RAISE EXCEPTION 'backup signing key metadata transition invalid'
                USING ERRCODE = 'P0001';
        END IF;
        RETURN NEW;
    END IF;

    IF NEW.revision <> OLD.revision + 1
       OR NOT (
           (OLD.status = 'staged' AND NEW.status IN ('active', 'revoked'))
           OR (OLD.status = 'active' AND NEW.status IN ('verify_only', 'revoked'))
           OR (OLD.status = 'verify_only' AND NEW.status IN ('active', 'revoked'))
       ) THEN
        RAISE EXCEPTION 'backup signing key status transition invalid'
            USING ERRCODE = 'P0001';
    END IF;

    IF NEW.status IN ('active', 'verify_only') AND NEW.activated_at IS NULL THEN
        RAISE EXCEPTION 'backup signing key activation timestamp required'
            USING ERRCODE = 'P0001';
    END IF;
    IF NEW.status = 'revoked'
       AND (NEW.revoked_at IS NULL
            OR NEW.revocation_reason_code NOT IN ('retired', 'key_compromised')) THEN
        RAISE EXCEPTION 'backup signing key revocation metadata required'
            USING ERRCODE = 'P0001';
    END IF;
    IF NEW.status <> 'revoked'
       AND (NEW.revoked_at IS NOT NULL OR NEW.revocation_reason_code IS NOT NULL) THEN
        RAISE EXCEPTION 'backup signing key revocation metadata invalid'
            USING ERRCODE = 'P0001';
    END IF;

    RETURN NEW;
END;
$$;

CREATE TRIGGER fuelops_backup_signing_key_guard
    BEFORE UPDATE OR DELETE ON fuelops_backup_signing_key
    FOR EACH ROW EXECUTE FUNCTION fuelops_backup_signing_key_guard();

CREATE TRIGGER fuelops_backup_signing_key_event_immutable
    BEFORE UPDATE OR DELETE ON fuelops_backup_signing_key_event
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();

CREATE FUNCTION fuelops_backup_manifest_key_reference_guard()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'backup manifest key reference cannot be deleted'
            USING ERRCODE = 'P0001';
    END IF;

    IF NEW.backup_id IS DISTINCT FROM OLD.backup_id
       OR NEW.key_id IS DISTINCT FROM OLD.key_id
       OR NEW.manifest_sha256 IS DISTINCT FROM OLD.manifest_sha256
       OR NEW.artifact_sha256 IS DISTINCT FROM OLD.artifact_sha256
       OR NEW.retained_until IS DISTINCT FROM OLD.retained_until
       OR NEW.recorded_at IS DISTINCT FROM OLD.recorded_at
       OR OLD.released_at IS NOT NULL
       OR NEW.released_at IS NULL
       OR NEW.release_reason_code <> 'archive_absent'
       OR NEW.revision <> OLD.revision + 1 THEN
        RAISE EXCEPTION 'backup manifest key reference transition invalid'
            USING ERRCODE = 'P0001';
    END IF;

    RETURN NEW;
END;
$$;

CREATE TRIGGER fuelops_backup_manifest_key_reference_guard
    BEFORE UPDATE OR DELETE ON fuelops_backup_manifest_key_reference
    FOR EACH ROW EXECUTE FUNCTION fuelops_backup_manifest_key_reference_guard();

CREATE TRIGGER fuelops_backup_manifest_key_reference_event_immutable
    BEFORE UPDATE OR DELETE ON fuelops_backup_manifest_key_reference_event
    FOR EACH ROW EXECUTE FUNCTION fuelops_append_only();
