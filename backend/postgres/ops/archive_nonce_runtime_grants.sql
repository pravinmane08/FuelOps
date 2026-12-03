-- Least-privilege grants for the synthetic archive-attestation nonce adapter.
-- Run as the function/table owner after migrations 0019 and 0020.
-- Supply an existing, dedicated, non-owner application role:
--   psql -v app_role=fuelops_nonce_runtime -f backend/postgres/ops/archive_nonce_runtime_grants.sql
-- This script intentionally does not create roles or change login/password policy.
\if :{?app_role}
\else
  \echo 'ERROR: pass -v app_role=<existing_non_owner_role>'
  \quit 2
\endif

REVOKE ALL PRIVILEGES
ON TABLE public.fuelops_archive_attestation_nonces
FROM PUBLIC;

REVOKE ALL
ON FUNCTION public.fuelops_cleanup_expired_archive_nonces(integer)
FROM PUBLIC;

GRANT USAGE ON SCHEMA public TO :"app_role";
GRANT SELECT (nonce_sha256),
      INSERT (nonce_sha256, expires_at)
ON TABLE public.fuelops_archive_attestation_nonces
TO :"app_role";
GRANT EXECUTE
ON FUNCTION public.fuelops_cleanup_expired_archive_nonces(integer)
TO :"app_role";
