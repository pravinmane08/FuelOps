-- Least-privilege grants for the synthetic archive-attestation nonce adapter.
-- Run as the schema/table owner using psql after migration 0019.
-- Supply an existing, dedicated, non-owner application role:
--   psql -v app_role=fuelops_nonce_runtime -f backend/postgres/ops/archive_nonce_runtime_grants.sql
-- This script intentionally does not create roles or change login/password policy.
\if :{?app_role}
\else
  \echo 'ERROR: pass -v app_role=<existing_non_owner_role>'
  \quit 2
\endif

REVOKE ALL PRIVILEGES
ON TABLE fuelops_archive_attestation_nonces
FROM PUBLIC;

-- The adapter needs expiry reads, expired-row deletion, digest/expiry inserts,
-- and RETURNING of the inserted digest. It receives no UPDATE, TRUNCATE,
-- REFERENCES, TRIGGER, or ownership rights.
GRANT SELECT (nonce_sha256, expires_at),
      INSERT (nonce_sha256, expires_at),
      DELETE (expires_at)
ON TABLE fuelops_archive_attestation_nonces
TO :"app_role";
