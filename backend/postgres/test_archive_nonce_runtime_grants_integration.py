"""Disposable PostgreSQL check for the actual archive nonce runtime grants."""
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
        with psycopg.connect(cls.dsn, autocommit=True) as conn:
            conn.execute("DROP ROLE IF EXISTS " + cls.role)
            conn.execute("CREATE ROLE " + cls.role + " NOLOGIN")
            conn.execute((root / "migrations/0019_archive_attestation_nonces.sql").read_text())
            conn.execute((root / "migrations/0020_archive_nonce_cleanup_function.sql").read_text())
            grant_sql = (root / "ops/archive_nonce_runtime_grants.sql").read_text()
            grant_sql = "\\n".join(line for line in grant_sql.splitlines() if not line.lstrip().startswith("\\\\"))
            grant_sql = grant_sql.replace(':"app_role"', '"' + cls.role + '"')
            conn.execute(grant_sql)
            conn.execute("DELETE FROM public.fuelops_archive_attestation_nonces")

    @classmethod
    def tearDownClass(cls):
        if not getattr(cls, "dsn", None) or psycopg is None:
            return
        with psycopg.connect(cls.dsn, autocommit=True) as conn:
            conn.execute("DROP OWNED BY " + cls.role)
            conn.execute("DROP FUNCTION IF EXISTS public.fuelops_cleanup_expired_archive_nonces(integer)")
            conn.execute("DROP TABLE IF EXISTS public.fuelops_archive_attestation_nonces")
            conn.execute("DROP ROLE IF EXISTS " + cls.role)

    def test_runtime_can_insert_and_run_bounded_cleanup_but_cannot_delete_or_update(self):
        digest = "a" * 64
        with psycopg.connect(self.dsn, autocommit=True) as owner:
            owner.execute(
                """INSERT INTO public.fuelops_archive_attestation_nonces
                   (nonce_sha256, expires_at)
                   SELECT lpad(to_hex(n), 64, '0'), clock_timestamp() - interval '1 hour'
                   FROM generate_series(1, 501) AS n"""
            )

        # Commit the permitted operations before testing denied privileges:
        # rollback after a permission error must not undo the successful cleanup.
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
            ).fetchone()[0], 500)
            conn.commit()

            conn.execute("SET ROLE " + self.role)
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                conn.execute("DELETE FROM public.fuelops_archive_attestation_nonces")
            conn.rollback()

            conn.execute("SET ROLE " + self.role)
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                conn.execute("UPDATE public.fuelops_archive_attestation_nonces SET expires_at = clock_timestamp()")
            conn.rollback()

        with psycopg.connect(self.dsn) as owner:
            remaining = owner.execute(
                """SELECT count(*) FROM public.fuelops_archive_attestation_nonces
                   WHERE expires_at <= clock_timestamp()"""
            ).fetchone()[0]
            self.assertEqual(remaining, 1)


if __name__ == "__main__":
    unittest.main()
