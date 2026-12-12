"""Synthetic contracts for PostgreSQL-backed archive nonce claims."""
import hashlib
import unittest
from datetime import datetime, timezone

from postgres.backup_nonce_claims import PostgresArchiveNonceClaims


class Cursor:
    def __init__(self, connection):
        self.connection = connection
        self.result = None

    def __enter__(self): return self
    def __exit__(self, *args): return False

    def execute(self, sql, params=None):
        self.connection.statements.append((sql, params))
        if "fuelops_cleanup_expired_archive_nonces" in sql:
            self.connection.cleanup_sql = sql
            self.connection.cleanup_params = params
        if "INSERT INTO" in sql:
            self.connection.insert_sql = sql
            digest, expires_at, guard_expiry = params
            if guard_expiry <= self.connection.now:
                self.result = None
            elif digest not in self.connection.claimed:
                self.connection.claimed.add(digest)
                self.result = (digest,)
            else:
                self.result = None

    def fetchone(self): return self.result


class Connection:
    def __init__(self, claimed):
        self.claimed = claimed
        self.now = datetime(2026, 12, 3, tzinfo=timezone.utc)
        self.statements = []
        self.insert_sql = ""
        self.cleanup_sql = ""
        self.cleanup_params = None
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def cursor(self): return Cursor(self)
    def commit(self): self.commits += 1
    def rollback(self): self.rollbacks += 1
    def close(self): self.closed = True


class NonceClaimTests(unittest.TestCase):
    def setUp(self):
        self.claimed = set()
        self.connections = []

        def factory():
            connection = Connection(self.claimed)
            self.connections.append(connection)
            return connection

        self.store = PostgresArchiveNonceClaims(factory)
        self.expiry = datetime(2026, 12, 4, tzinfo=timezone.utc)

    def test_nonce_is_single_use_across_store_instances(self):
        nonce = "synthetic_nonce_1234567890"
        self.assertTrue(self.store.claim(nonce, expires_at=self.expiry))
        other = PostgresArchiveNonceClaims(self.store._connect)
        self.assertFalse(other.claim(nonce, expires_at=self.expiry))
        self.assertEqual(len(self.claimed), 1)

    def test_only_hash_is_sent_to_database(self):
        nonce = "synthetic_nonce_1234567890"
        self.store.claim(nonce, expires_at=self.expiry)
        statements = self.connections[0].statements
        insert_sql, params = next(x for x in statements if "INSERT INTO" in x[0])
        self.assertEqual(params[0], hashlib.sha256(nonce.encode()).hexdigest())
        self.assertNotIn(nonce, repr(statements))

    def test_expired_nonce_is_not_reinserted_after_cleanup(self):
        expired = datetime(2026, 12, 2, tzinfo=timezone.utc)
        self.assertFalse(self.store.claim("synthetic_nonce_1234567890", expires_at=expired))
        connection = self.connections[0]
        self.assertIn("WHERE %s > clock_timestamp()", connection.insert_sql)
        self.assertEqual(connection.commits, 1)
        self.assertEqual(self.claimed, set())

    def test_cleanup_uses_bounded_security_definer_function(self):
        self.store.claim("synthetic_nonce_1234567890", expires_at=self.expiry)
        connection = self.connections[0]
        self.assertIn("fuelops_cleanup_expired_archive_nonces", connection.cleanup_sql)
        self.assertEqual(connection.cleanup_params, (500,))
        self.assertNotIn("DELETE FROM", connection.cleanup_sql.upper())

    def test_rejects_invalid_nonce_and_naive_expiry(self):
        self.assertFalse(self.store.claim("bad", expires_at=self.expiry))
        self.assertFalse(self.store.claim(
            "synthetic_nonce_1234567890", expires_at=datetime(2026, 12, 4)
        ))

    def test_commits_and_closes_connection(self):
        self.store.claim("synthetic_nonce_1234567890", expires_at=self.expiry)
        connection = self.connections[0]
        self.assertEqual(connection.commits, 1)
        self.assertTrue(connection.closed)
        self.assertEqual(connection.rollbacks, 0)

    def test_rolls_back_on_database_error(self):
        class Broken(Connection):
            def cursor(self):
                raise RuntimeError("synthetic database failure")

        connection = Broken(self.claimed)
        store = PostgresArchiveNonceClaims(lambda: connection)
        with self.assertRaises(RuntimeError):
            store.claim("synthetic_nonce_1234567890", expires_at=self.expiry)
        self.assertEqual(connection.rollbacks, 1)
        self.assertTrue(connection.closed)


if __name__ == "__main__":
    unittest.main()
