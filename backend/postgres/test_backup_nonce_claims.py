"""Synthetic contracts for PostgreSQL-backed archive nonce claims."""
import hashlib
import unittest
from datetime import datetime, timedelta, timezone

from postgres.backup_nonce_claims import PostgresArchiveNonceClaims


class Cursor:
    def __init__(self, connection):
        self.connection = connection
        self.result = None
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def execute(self, sql, params=None):
        self.connection.statements.append((sql, params))
        if sql.lstrip().startswith("INSERT"):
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
            c = Connection(self.claimed)
            self.connections.append(c)
            return c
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
        sql, params = next(x for x in self.connections[0].statements if x[0].lstrip().startswith("INSERT"))
        self.assertEqual(params[0], hashlib.sha256(nonce.encode()).hexdigest())
        self.assertNotIn(nonce, repr(self.connections[0].statements))

    def test_expired_nonce_is_not_reinserted_after_cleanup(self):
        expired = datetime(2026, 12, 2, tzinfo=timezone.utc)
        self.assertFalse(self.store.claim("synthetic_nonce_1234567890", expires_at=expired))
        insert = self.connections[0].insert_sql
        self.assertIn("WHERE %s > clock_timestamp()", insert)
        self.assertEqual(self.connections[0].commits, 1)
        self.assertEqual(self.claimed, set())

    def test_cleanup_uses_bounded_security_definer_function(self):
        self.store.claim("synthetic_nonce_1234567890", expires_at=self.expiry)
        sql, params = self.connections[0].statements[0]
        self.assertIn("fuelops_cleanup_expired_archive_nonces", sql)
        self.assertEqual(params, (500,))
        self.assertNotIn("DELETE FROM", sql.upper())

    def test_rejects_invalid_nonce_and_naive_expiry(self):
        self.assertFalse(self.store.claim("bad", expires_at=self.expiry))
        self.assertFalse(self.store.claim("synthetic_nonce_1234567890",
                                          expires_at=datetime(2026, 12, 4)))

    def test_commits_and_closes_connection(self):
        self.store.claim("synthetic_nonce_1234567890", expires_at=self.expiry)
        c = self.connections[0]
        self.assertEqual(c.commits, 1)
        self.assertTrue(c.closed)
        self.assertEqual(c.rollbacks, 0)

    def test_rolls_back_on_database_error(self):
        class Broken(Connection):
            def cursor(self):
                raise RuntimeError("synthetic database failure")
        c = Broken(self.claimed)
        store = PostgresArchiveNonceClaims(lambda: c)
        with self.assertRaises(RuntimeError):
            store.claim("synthetic_nonce_1234567890", expires_at=self.expiry)
        self.assertEqual(c.rollbacks, 1)
        self.assertTrue(c.closed)


if __name__ == "__main__":
    unittest.main()
