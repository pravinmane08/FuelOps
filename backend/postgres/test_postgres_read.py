"""Synthetic PostgreSQL read pages and query-plan contracts.

Run only against the disposable FUELOPS_POSTGRES_DSN database. Each test
creates an isolated schema and removes it afterwards.
"""
from io import BytesIO
import json
import os
import unittest
import uuid

try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None

from postgres.dashboard_read import (
    BALANCE_SQL, MOVEMENT_PAGE_SQL, SHIFT_PAGE_SQL, PostgresReadStore,
    application,
)
from postgres.migrate import apply_migrations
from stock_api import Principal

DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)

OPEN = """INSERT INTO fuelops_shift_open
    (tenant, station, shift_id, product, opening_milli, actor, idempotency_key)
    VALUES (%s, %s, %s, %s, %s, %s, %s)"""
MOVEMENT = """INSERT INTO fuelops_stock_movement
    (tenant, station, product, kind, quantity_milli, reference, actor, idempotency_key)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"""
CLOSE = """INSERT INTO fuelops_shift_close
    (tenant, station, shift_id, product, opening_milli, closing_milli,
     rate_paise, collected_paise, actor, idempotency_key)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""
APPROVE = """INSERT INTO fuelops_shift_approval
    (tenant, station, shift_id, actor, idempotency_key)
    VALUES (%s, %s, %s, %s, %s)"""


@unittest.skipUnless(ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database")
class PostgresReadTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_read_" + uuid.uuid4().hex
        self.admin = psycopg.connect(DSN, autocommit=True)
        self.admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.db = psycopg.connect(DSN)
        self.db.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema)))
        self.db.commit()
        apply_migrations(self.db)
        self.reads = PostgresReadStore(self.db)

    def tearDown(self):
        self.db.close()
        self.admin.execute(
            sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)))
        self.admin.close()

    def seed(self):
        self.db.execute(OPEN, ("tenant-a", "station-1", "shift-1", "diesel", 100000, "operator", "o1"))
        self.db.execute(OPEN, ("tenant-a", "station-1", "shift-2", "diesel", 200000, "operator", "o2"))
        self.db.execute(OPEN, ("tenant-a", "station-1", "shift-3", "petrol", 0, "operator", "o3"))
        self.db.execute(OPEN, ("tenant-b", "station-1", "shift-1", "diesel", 0, "operator", "o1"))
        self.db.execute(MOVEMENT, ("tenant-a", "station-1", "diesel", "RECEIPT", 100000,
                                   "delivery-1", "operator", "m1"))
        self.db.execute(MOVEMENT, ("tenant-a", "station-1", "diesel", "DISPENSE", 25000,
                                   "shift-1", "operator", "m2"))
        self.db.execute(MOVEMENT, ("tenant-a", "station-1", "petrol", "RECEIPT", 50000,
                                   "delivery-2", "operator", "m3"))
        self.db.execute(MOVEMENT, ("tenant-b", "station-1", "diesel", "RECEIPT", 999000,
                                   "delivery-1", "operator", "m1"))
        self.db.execute(CLOSE, ("tenant-a", "station-1", "shift-1", "diesel", 100000, 125000,
                                6000, 150000, "operator", "c1"))
        self.db.execute(APPROVE, ("tenant-a", "station-1", "shift-1", "supervisor", "a1"))
        self.db.commit()

    def counts(self):
        return tuple(self.db.execute("SELECT count(*) FROM " + table).fetchone()[0]
                     for table in ("fuelops_stock_movement", "fuelops_shift_open",
                                   "fuelops_shift_close", "fuelops_shift_approval"))

    def request(self, app, method, suffix, *, principal=None, query=""):
        env = {
            "REQUEST_METHOD": method, "PATH_INFO": "/v1/stations/station-1/" + suffix,
            "QUERY_STRING": query, "wsgi.input": BytesIO(),
        }
        if principal is not None:
            env["fuelops.principal"] = principal
        response = []
        body = b"".join(app(env, lambda status, headers: response.append((status, headers))))
        self.assertIn(("Cache-Control", "no-store"), response[0][1])
        return response[0][0], json.loads(body)

    def test_scoped_keyset_pages_and_lifecycle_snapshots(self):
        self.seed()
        before = self.counts()
        self.assertEqual(self.reads.balance("tenant-a", "station-1", "diesel")["balance_litres"],
                         "75.000")
        self.assertEqual(self.reads.balance("tenant-b", "station-1", "diesel")["balance_litres"],
                         "999.000")
        first = self.reads.movements("tenant-a", "station-1", "diesel", 0, 1)
        self.assertEqual(first["items"][0]["reference"], "delivery-1")
        self.assertEqual(first["next_cursor"], first["items"][0]["id"])
        self.assertNotIn("idempotency_key", first["items"][0])
        second = self.reads.movements("tenant-a", "station-1", "diesel",
                                      first["next_cursor"], 1)
        self.assertEqual(second["items"][0]["kind"], "DISPENSE")
        self.assertIsNone(second["next_cursor"])
        self.assertEqual(self.reads.movements("tenant-a", "station-1", "unknown", 0, 25)["items"], [])
        shifts = self.reads.shift_page("tenant-a", "station-1", "diesel", 0, 1)
        self.assertEqual(shifts["items"][0]["state"], "APPROVED")
        self.assertEqual(shifts["items"][0]["close"]["expected_rupees"], "1500.00")
        self.assertEqual(shifts["items"][0]["approval"]["close_id"],
                         shifts["items"][0]["close"]["id"])
        self.assertEqual(shifts["next_cursor"], shifts["items"][0]["open"]["id"])
        next_page = self.reads.shift_page("tenant-a", "station-1", "diesel",
                                         shifts["next_cursor"], 1)
        self.assertEqual(next_page["items"][0]["state"], "OPEN")
        self.assertIsNone(next_page["items"][0]["close"])
        self.assertIsNone(next_page["items"][0]["approval"])
        self.assertIsNone(next_page["next_cursor"])
        other = self.reads.shift_page("tenant-b", "station-1", "diesel", 0, 25)
        self.assertEqual([(item["shift_id"], item["state"]) for item in other["items"]],
                         [("shift-1", "OPEN")])
        self.assertEqual(self.counts(), before)

    def test_read_only_wsgi_authorizes_before_query_and_rejects_commands(self):
        self.seed()
        app = application(self.db)
        viewer = Principal("tenant-a", "viewer-a", "viewer", frozenset(("station-1",)))
        forbidden = Principal("tenant-a", "viewer-a", "viewer", frozenset(("station-2",)))
        self.assertEqual(self.request(app, "GET", "stock/diesel", principal=viewer)[1]["balance_litres"],
                         "75.000")
        for suffix in ("movements", "shifts"):
            self.assertEqual(self.request(app, "GET", suffix, query="product=diesel")[0],
                             "401 Unauthorized")
            self.assertEqual(self.request(app, "GET", suffix, principal=forbidden,
                                          query="product=diesel")[0], "403 Forbidden")
            self.assertEqual(self.request(app, "GET", suffix, principal=viewer,
                                          query="product=diesel&tenant=tenant-b")[0],
                             "400 Bad Request")
            self.assertEqual(self.request(app, "POST", suffix, principal=viewer)[0],
                             "405 Method Not Allowed")
        self.assertEqual(self.request(app, "GET", "stock/diesel", principal=viewer,
                                      query="tenant=tenant-b")[0], "400 Bad Request")
        self.assertEqual(self.request(app, "POST", "shifts/open", principal=viewer)[0],
                         "404 Not Found")

    def test_scoped_queries_have_eligible_keyset_indexes(self):
        self.seed()
        # Tiny synthetic tables normally favor sequential scans. Disable them
        # only for this eligibility check, not as a production planner policy.
        self.db.execute("SET LOCAL enable_seqscan = off")
        cases = (
            (MOVEMENT_PAGE_SQL, ("tenant-a", "station-1", "diesel", 0, 2),
             "fuelops_movement_scope"),
            (SHIFT_PAGE_SQL, ("tenant-a", "station-1", "diesel", 0, 2),
             "fuelops_shift_open_scope"),
            (BALANCE_SQL, ("tenant-a", "station-1", "diesel"),
             "fuelops_movement_scope"),
        )
        for statement, parameters, index in cases:
            with self.subTest(index=index, statement=statement):
                plan = self.db.execute("EXPLAIN (FORMAT JSON) " + statement, parameters).fetchone()[0]
                self.assertIn(index, json.dumps(plan))


if __name__ == "__main__":
    unittest.main()
