-- Constrained cleanup capability for the archive nonce runtime role.
-- The function owner must be a trusted migration/table owner.
-- Runtime callers receive EXECUTE only; they cannot delete arbitrary nonce rows.
CREATE OR REPLACE FUNCTION public.fuelops_cleanup_expired_archive_nonces(
    p_batch_size integer DEFAULT 500
)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_deleted integer;
BEGIN
    IF p_batch_size IS NULL OR p_batch_size < 1 OR p_batch_size > 500 THEN
        RAISE EXCEPTION 'archive_nonce_cleanup_batch_size_invalid'
            USING ERRCODE = '22023';
    END IF;

    WITH expired AS (
        SELECT nonce_sha256
        FROM public.fuelops_archive_attestation_nonces
        WHERE expires_at <= clock_timestamp()
        ORDER BY expires_at, nonce_sha256
        FOR UPDATE SKIP LOCKED
        LIMIT p_batch_size
    )
    DELETE FROM public.fuelops_archive_attestation_nonces AS nonce
    USING expired
    WHERE nonce.nonce_sha256 = expired.nonce_sha256;

    GET DIAGNOSTICS v_deleted = ROW_COUNT;
    RETURN v_deleted;
END;
$function$;

REVOKE ALL
ON FUNCTION public.fuelops_cleanup_expired_archive_nonces(integer)
FROM PUBLIC;
