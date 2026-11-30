"""Disposable synthetic PostgreSQL lease reuse and backpressure integration."""
import unittest
import uuid

try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None

from postgres.connection_pool import SyntheticConnectionPool
from postgres.correction_gateway import application
from postgres.migrate import apply_migrations
from postgres.request_deadline import RequestDeadline
from postgres.synthetic_connect import SyntheticPostgresConnect
from postgres.test_correction_gateway import (
    AUDIENCE, COMMAND, DSN, ENABLED, GatewayRequests, ISSUER, READ, verify,
)
from postgres.test_postgres_correction_api import CLOSE, OPEN
from stock_api import ApiError


@unittest.skipUnless(ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database")
class PostgresConnectionPoolTests(GatewayRequests, unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_pool_" + uuid.uuid4().hex
        self.admin = psycopg.connect(DSN, autocommit=True)
        self.admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.connections = []
        self.pool = SyntheticConnectionPool(self.connect, max_size=1, acquire_timeout=0.05)
        with self.pool.lease() as db:
            apply_migrations(db, expected_schema=self.schema)
            db.execute(OPEN, (
                "tenant-a", "station-1", "shift-1", "diesel", 100000,
                "operator", "open-1",
            ))
            db.execute(CLOSE, (
                "tenant-a", "station-1", "shift-1", "diesel", 100000, 110000,
                6000, 59000, "operator", "close-1",
            ))
            db.commit()
        self.events = []
        self.app = application(
            self.pool.lease, verify, ISSUER, AUDIENCE, self.events.append,
            identity_clock=lambda: 1000,
        )

    def connect(self, *, deadline=None):
        db = psycopg.connect(DSN, connect_timeout=5)
        try:
            db.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema)))
            db.commit()
        except BaseException:
            db.close()
            raise
        self.connections.append(db)
        return db

    def tearDown(self):
        self.pool.close()
        self.admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)))
        self.admin.close()

    def test_real_gateway_reuses_one_idle_connection_and_bounds_capacity(self):
        with self.pool.lease() as held:
            pid = held.info.backend_pid
            denied, body = self.request(self.app, "POST", COMMAND, token="viewer-token",
                                        payload=self.payload(), key="fix-denied")
            self.assertEqual((denied[0], body["error"]), ("403 Forbidden", "permission_denied"))
            saturated, body = self.request(self.app, "GET", READ)
            self.assertEqual((saturated[0], body["error"]),
                             ("503 Service Unavailable", "connection_pool_exhausted"))
        created, fact = self.request(self.app, "POST", COMMAND, payload=self.payload(), key="fix-1")
        replay, same = self.request(self.app, "POST", COMMAND, payload=self.payload(), key="fix-1")
        read, stored = self.request(self.app, "GET", READ)
        self.assertEqual([created[0], replay[0], read[0]],
                         ["201 Created", "200 OK", "200 OK"])
        self.assertEqual(fact, same)
        self.assertEqual(fact, stored)
        self.assertEqual(len(self.connections), 1)
        with self.pool.lease() as reused:
            self.assertEqual(reused.info.backend_pid, pid)
            self.assertEqual(reused.execute(
                "SELECT count(*) FROM fuelops_shift_cash_correction"
            ).fetchone()[0], 1)
            reused.commit()
        self.assertEqual([event["status"] for event in self.events], [403, 503, 201, 200, 200])
        self.assertNotIn("fix-1", str(self.events))

    def test_request_deadline_bounds_real_pool_wait_before_sql(self):
        app = application(
            self.pool.lease, verify, ISSUER, AUDIENCE, self.events.append,
            identity_clock=lambda: 1000, request_timeout=0.02,
        )
        with self.pool.lease():
            response, body = self.request(app, "GET", READ)
        self.assertEqual((response[0], body), (
            "503 Service Unavailable", {"error": "request_deadline_exceeded"},
        ))
        self.assertEqual(len(self.connections), 1)
        self.assertEqual(self.events[-1]["status"], 503)

    def test_non_idle_lease_is_discarded_before_next_request(self):
        with self.pool.lease() as first:
            pid = first.info.backend_pid
            first.execute("SELECT 1")
            self.assertEqual(first.info.transaction_status.name, "INTRANS")
        self.assertTrue(first.closed)
        with self.pool.lease() as second:
            self.assertNotEqual(pid, second.info.backend_pid)
            self.assertEqual(second.info.transaction_status.name, "IDLE")
        self.assertEqual(len(self.connections), 2)

    def test_deadline_aware_factory_uses_only_disposable_loopback_schema(self):
        factory = SyntheticPostgresConnect(DSN, self.schema, connect_timeout=2)
        pool = SyntheticConnectionPool(factory, max_size=1)
        try:
            # A new libpq connection cannot honor a sub-two-second budget:
            # reject before opening a socket rather than rounding up.
            with self.assertRaises(ApiError) as caught:
                with pool.lease(deadline=RequestDeadline(0.05)):
                    self.fail("short budget opened a connection")
            self.assertEqual((caught.exception.status, caught.exception.code),
                             (503, "request_deadline_exceeded"))
            with pool.lease(deadline=RequestDeadline(3)) as db:
                self.assertEqual(db.execute("SELECT current_schema()").fetchone()[0],
                                 self.schema)
                self.assertEqual(db.execute("SHOW transaction_isolation").fetchone()[0],
                                 "read committed")
                db.commit()
        finally:
            pool.close()
        with self.pool.lease() as db:
            self.assertEqual(db.execute(
                "SELECT count(*) FROM fuelops_shift_cash_correction"
            ).fetchone()[0], 0)
            db.commit()


if __name__ == "__main__":
    unittest.main()
