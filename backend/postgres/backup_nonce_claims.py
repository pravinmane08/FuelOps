"""PostgreSQL-backed single-use nonce claims for synthetic backup attestations.

The database primary key is the cross-process replay barrier. Callers provide
an already-open PostgreSQL connection factory; this module never opens a
network connection or stores the raw nonce.
"""
import hashlib
import re
from datetime import datetime, timezone

_NONCE = re.compile(r"^[A-Za-z0-9_-]{22,86}$")
_CLEANUP_BATCH_SIZE = 500


class PostgresArchiveNonceClaims:
    """Atomically claim an attestation nonce in a caller-managed PostgreSQL DB."""

    def __init__(self, connection_factory, *, table="fuelops_archive_attestation_nonces"):
        if not callable(connection_factory):
            raise ValueError("archive_nonce_connection_factory_required")
        if not isinstance(table, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", table):
            raise ValueError("archive_nonce_table_invalid")
        self._connect = connection_factory
        self._table = table

    def claim(self, nonce, *, expires_at):
        """Return True once; False for replay or an already-expired claim.

        PostgreSQL time is authoritative for cleanup and the insert guard.
        Cleanup is deliberately bounded and uses SKIP LOCKED so a claim does
        not turn into an unbounded table delete or wait behind another worker's
        cleanup batch. Subsequent claims drain additional expired rows.
        """
        if not isinstance(nonce, str) or not _NONCE.fullmatch(nonce):
            return False
        if not isinstance(expires_at, datetime) or expires_at.tzinfo is None:
            return False
        digest = hashlib.sha256(nonce.encode("ascii")).hexdigest()
        table = self._table
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""WITH expired AS (
                            SELECT nonce_sha256 FROM {table}
                            WHERE expires_at <= clock_timestamp()
                            ORDER BY expires_at
                            LIMIT {_CLEANUP_BATCH_SIZE}
                            FOR UPDATE SKIP LOCKED
                        )
                        DELETE FROM {table} AS claims
                        USING expired
                        WHERE claims.nonce_sha256 = expired.nonce_sha256"""
                )
                cursor.execute(
                    f"""INSERT INTO {table} (nonce_sha256, expires_at)
                        SELECT %s, %s
                        WHERE %s > clock_timestamp()
                        ON CONFLICT (nonce_sha256) DO NOTHING
                        RETURNING nonce_sha256""",
                    (digest, expires_at.astimezone(timezone.utc),
                     expires_at.astimezone(timezone.utc)),
                )
                claimed = cursor.fetchone() is not None
            connection.commit()
            return claimed
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
