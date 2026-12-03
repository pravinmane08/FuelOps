"""Disposable PostgreSQL check for archive nonce runtime grants.

Requires FUELOPS_POSTGRES_DSN pointing at a disposable PostgreSQL database.
Creates and drops only a synthetic role and the synthetic nonce table/function.
"""
import os
import unittest
from pathlib import Path

try:
    import psycopg
except ImportError:  # pragma: no cover - optional CI dependency
    psycopg = None


class ArchiveNonceRuntimeGrantIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = os.environ.get("FUELOPS_POSTGRES_DSN")
        if not cls.dsn or psycopg is None:
            raise unittest.SkipTest("disposable PostgreSQL DSN and psycopg required")
        cls.role = "fuelops_nonce_runtime_ci"
        root = Path(__file__).resolve().parent
        migrations = root / "migrations"
        with psycopg.connect(cls.dsn, autocommit=True) as conn:
            conn.execute("DROP ROLE IF EXISTS " + cls.role)
            conn.execute("CREATE ROLE " + cls.role + " NOLOGIN")
            conn.execute((migrations / "0019_archive_attestation_nonces.sql").read_text())
            conn.execute((migrations / "0020_archive_nonce_cleanup_function.sql").read_text())
            conn.execute("REVOKE ALL PRIVILEGES ON TABLE public.fuelops_archive_attestation_nonces FROM PUBLIC")
            conn.execute("REVOKE ALL ON FUNCTION public.fuelops_cleanup_expired_archive_nonces(integer) FROM PUBLIC")
            conn.execute("GRANT USAGE ON SCHEMA public TO " + cls.role)
            conn.execute("GRANT SELECT (nonce_sha256), INSERT (nonce_sha256, expires_at) ON TABLE public.fuelops_archive_attestation_nonces TO " + cls.role)
            conn.execute("GRANT EXECUTE ON FUNCTION public.fuelops_cleanup_expired_archive_nonces(integer) TO " + cls.role)
            conn.execute("DELETE FROM public.fuelops_archive_attestation_nonces")

    @classmethod
    def tearDownClass(cls):
        if not getattr(cls, "dsn", None) or psycopg is None:
            return
        with psycopg.connect(cls.dsn, autocommit=True) as conn:
            conn.execute("DROP ROLE IF EXISTS " + cls.role)
            conn.execute("DROP FUNCTION IF EXISTS public.fuelops_cleanup_expired_archive_nonces(integer)")
            conn.execute("DROP TABLE IF EXISTS public.fuelops_archive_attestation_nonces")

    def test_runtime_can_claim_and_cleanup_but_cannot_delete_or_update(self):
        digest = "a" * 64
        with psycopg.connect(self.dsn) as conn:
            conn.execute("SET ROLE " + self.role)
            inserted = conn.execute(
                """INSERT INTO public.fuelops_archive_attestation_nonces
                   (nonce_sha256, expires_at) VALUES (%s, clock_timestamp() + interval '1 hour')
                   RETURNING nonce_sha256""",
                (digest,),
            ).fetchone()
            self.assertEqual(inserted[0].strip(), digest)
            self.assertEqual(conn.execute(
                "SELECT public.fuelops_cleanup_expired_archive_nonces(%s)", (500,)
            ).fetchone()[0], 0)
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                conn.execute("DELETE FROM public.fuelops_archive_attestation_nonces")
            conn.rollback()
            conn.execute("SET ROLE " + self.role)
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                conn.execute("UPDATE public.fuelops_archive_attestation_nonces SET expires_at = clock_timestamp()")
            conn.rollback()


if __name__ == "__main__":
    unittest.main()
