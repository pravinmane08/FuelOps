"""Real PostgreSQL concurrency and bounded-cleanup contracts for synthetic nonce claims.

Runs only when FUELOPS_POSTGRES_DSN points to a disposable synthetic test DB.
"""
import hashlib
import os
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import psycopg
    from psycopg import sql
except ImportError:  # pragma: no cover - optional outside PostgreSQL CI
    psycopg = None
    sql = None

from postgres.backup_nonce_claims import PostgresArchiveNonceClaims


@unittest.skipUnless(
    psycopg is not None and os.environ.get("FUELOPS_POSTGRES_DSN"),
    "requires psycopg and disposable FUELOPS_POSTGRES_DSN",
)
class PostgresNonceConcurrencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = "nonce_test_" + uuid.uuid4().hex
        cls.dsn = os.environ["FUELOPS_POSTGRES_DSN"]
        with psycopg.connect(cls.dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(cls.schema)))
            conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(cls.schema)))
            migration = Path(__file__).with_name("migrations") / "0019_archive_attestation_nonces.sql"
            conn.execute(migration.read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        with psycopg.connect(cls.dsn, autocommit=True) as conn:
            conn.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(cls.schema))
            )

    @classmethod
    def store(cls):
        def connect():
            conn = psycopg.connect(cls.dsn)
            conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(cls.schema)))
            return conn
        return PostgresArchiveNonceClaims(connect)

    def test_two_independent_connections_cannot_claim_same_nonce(self):
        stores = (self.store(), self.store())
        barrier = threading.Barrier(2)
        expiry = datetime.now(timezone.utc) + timedelta(minutes=5)
        nonce = "synthetic_concurrent_nonce_123456789"

        def claim(store):
            barrier.wait(timeout=5)
            return store.claim(nonce, expires_at=expiry)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, stores))

        self.assertEqual(sorted(results), [False, True])
        digest = hashlib.sha256(nonce.encode("ascii")).hexdigest()
        with psycopg.connect(self.dsn) as conn:
            conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema)))
            count = conn.execute(
                "SELECT count(*) FROM fuelops_archive_attestation_nonces WHERE nonce_sha256 = %s",
                (digest,),
            ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_claim_survives_connection_and_store_recreation(self):
        nonce = "synthetic_restart_nonce_123456789"
        expiry = datetime.now(timezone.utc) + timedelta(minutes=5)
        self.assertTrue(self.store().claim(nonce, expires_at=expiry))
        self.assertFalse(self.store().claim(nonce, expires_at=expiry))

    def test_expiry_cleanup_processes_at_most_one_batch(self):
        with psycopg.connect(self.dsn) as conn:
            conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema)))
            conn.execute(
                """INSERT INTO fuelops_archive_attestation_nonces (nonce_sha256, expires_at)
                   SELECT repeat('0', 32) || md5('synthetic-expired-' || n::text),
                          clock_timestamp() - interval '1 minute'
                   FROM generate_series(1, 505) AS n"""
            )
        expiry = datetime.now(timezone.utc) + timedelta(minutes=5)
        self.assertTrue(self.store().claim("synthetic_cleanup_nonce_123456789", expires_at=expiry))
        with psycopg.connect(self.dsn) as conn:
            conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema)))
            remaining = conn.execute(
                "SELECT count(*) FROM fuelops_archive_attestation_nonces WHERE expires_at <= clock_timestamp()"
            ).fetchone()[0]
        self.assertEqual(remaining, 5)


if __name__ == "__main__":
    unittest.main()
