-- Synthetic reference schema for cross-process single-use archive attestations.
-- Raw nonces are never persisted; only SHA-256 digests are stored.
CREATE TABLE IF NOT EXISTS fuelops_archive_attestation_nonces (
    nonce_sha256 CHAR(64) PRIMARY KEY
        CHECK (nonce_sha256 ~ '^[0-9a-f]{64}$'),
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS fuelops_archive_attestation_nonces_expiry_idx
    ON fuelops_archive_attestation_nonces (expires_at);
