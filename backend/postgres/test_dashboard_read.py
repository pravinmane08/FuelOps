"""Synthetic PostgreSQL dashboard pagination and query-plan contracts."""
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
    MOVEMENT_PAGE_SQL, SHIFT_PAGE_SQL, application,
)
from postgres.migrate import apply_migrations
from stock_api import Principal


DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)
SUPERVISOR = Principal(
    "tenant-a", "supervisor-a", "supervisor", frozenset(("station-1",)),
)
VIEWER = Principal(
    "tenant-a", "viewer-a", "viewer", frozenset(("station-1",)),
)
OTHER_TENANT = Principal(
    "tenant-b", "supervisor-b", "supervisor", frozenset(("station-1",)),
)
OTHER_STATION = Principal(
    "tenant-a", "supervisor-a", "supervisor", frozenset(("station-2",)),
)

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


@unittest.skipUnless(
    ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database",
)
class PostgresDashboardReadTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_dashboard_" + uuid.uuid4().hex
        self.admin = psycopg.connect(DSN, autocommit=True)
        self.admin.execute(
            sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)),
        )
        self.db = self.connect()
        apply_migrations(self.db)
        self.app = application(self.db)

    def tearDown(self):
        self.db.close()
        self.admin.execute(
            sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)),
        )
        self.admin.close()

    def connect(self):
        conn = psycopg.connect(DSN)
        conn.execute(
            sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema)),
        )
        conn.execute("SET lock_timeout = '10s'")
        conn.commit()
        return conn

    def seed(self):
        self.db.execute(MOVEMENT, (
            "tenant-a", "station-1", "diesel", "RECEIPT",
            100000, "delivery-1", "operator-a", "receipt-1",
        ))
        self.db.execute(OPEN, (
            "tenant-a", "station-1", "shift-1", "diesel",
            100000, "operator-a", "open-1",
        ))
        self.db.execute(MOVEMENT, (
            "tenant-a", "station-1", "diesel", "DISPENSE",
            10000, "shift-1", "operator-a", "dispense-1",
        ))
        self.db.execute(CLOSE, (
            "tenant-a", "station-1", "shift-1", "diesel",
            100000, 110000, 6000, 60000, "operator-a", "close-1",
        ))
        self.db.execute(APPROVE, (
            "tenant-a", "station-1", "shift-1", "supervisor-a", "approve-1",
        ))
        self.db.execute(MOVEMENT, (
            "tenant-a", "station-1", "diesel", "RECEIPT",
            50000, "delivery-2", "operator-a", "receipt-2",
        ))
        self.db.execute(OPEN, (
            "tenant-a", "station-1", "shift-2", "diesel",
            110000, "operator-a", "open-2",
        ))
        # Reused fact IDs in another tenant must remain outside tenant-a pages.
        self.db.execute(MOVEMENT, (
            "tenant-b", "station-1", "diesel", "RECEIPT",
            999000, "delivery-1", "operator-b", "receipt-1",
        ))
        self.db.execute(OPEN, (
            "tenant-b", "station-1", "shift-1", "diesel",
            0, "operator-b", "open-1",
        ))
        self.db.commit()

    @staticmethod
    def request(app, method, path, *, principal=VIEWER, query=""):
        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "CONTENT_LENGTH": "0",
            "wsgi.input": BytesIO(b""),
        }
        if principal is not None:
            environ["fuelops.principal"] = principal
        response = []
        body = b"".join(
            app(environ, lambda status, headers: response.append((status, headers))),
        )
        return response[0][0], json.loads(body)

    def test_movement_pages_are_keyset_scoped_and_read_only(self):
        self.seed()
        before = self.db.execute(
            "SELECT count(*) FROM fuelops_stock_movement",
        ).fetchone()[0]
        status, first = self.request(
            self.app, "GET", "/v1/stations/station-1/movements",
            query="product=diesel&limit=2",
        )
        self.assertEqual(status, "200 OK")
        self.assertEqual(
            (first["tenant"], first["station"], first["product"], first["limit"]),
            ("tenant-a", "station-1", "diesel", 2),
        )
        self.assertEqual(
            [item["reference"] for item in first["items"]],
            ["delivery-1", "shift-1"],
        )
        self.assertEqual(first["next_cursor"], first["items"][-1]["id"])
        self.assertTrue(all("idempotency_key" not in item for item in first["items"]))
        status, second = self.request(
            self.app, "GET", "/v1/stations/station-1/movements",
            query="product=diesel&limit=2&after=" + str(first["next_cursor"]),
        )
        self.assertEqual(status, "200 OK")
        self.assertEqual([item["reference"] for item in second["items"]], ["delivery-2"])
        self.assertIsNone(second["next_cursor"])
        other = self.request(
            self.app, "GET", "/v1/stations/station-1/movements",
            principal=OTHER_TENANT, query="product=diesel",
        )[1]
        self.assertEqual([item["reference"] for item in other["items"]], ["delivery-1"])
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM fuelops_stock_movement").fetchone()[0],
            before,
        )

    def test_shift_pages_join_one_consistent_lifecycle_snapshot(self):
        self.seed()
        status, first = self.request(
            self.app, "GET", "/v1/stations/station-1/shifts",
            query="product=diesel&limit=1",
        )
        self.assertEqual(status, "200 OK")
        item = first["items"][0]
        self.assertEqual((item["shift_id"], item["state"]), ("shift-1", "APPROVED"))
        self.assertEqual(item["open"]["opening_meter_litres"], "100.000")
        self.assertEqual(item["open"]["actor"], "operator-a")
        self.assertEqual(item["close"]["meter_volume_litres"], "10.000")
        self.assertEqual(item["close"]["ledger_dispensed_litres"], "10.000")
        self.assertEqual(item["close"]["expected_rupees"], "600.00")
        self.assertEqual(item["close"]["cash_variance_rupees"], "0.00")
        self.assertEqual(item["close"]["actor"], "operator-a")
        self.assertEqual(item["approval"]["actor"], "supervisor-a")
        self.assertEqual(first["next_cursor"], item["open"]["id"])

        status, second = self.request(
            self.app, "GET", "/v1/stations/station-1/shifts",
            query="product=diesel&limit=1&after=" + str(first["next_cursor"]),
        )
        self.assertEqual(status, "200 OK")
        self.assertEqual(
            [(row["shift_id"], row["state"]) for row in second["items"]],
            [("shift-2", "OPEN")],
        )
        self.assertIsNone(second["items"][0]["close"])
        self.assertIsNone(second["items"][0]["approval"])
        self.assertIsNone(second["next_cursor"])

        other = self.request(
            self.app, "GET", "/v1/stations/station-1/shifts",
            principal=OTHER_TENANT, query="product=diesel",
        )[1]
        self.assertEqual(
            [(row["shift_id"], row["state"]) for row in other["items"]],
            [("shift-1", "OPEN")],
        )

    def test_authorization_precedes_query_validation_and_reads_fail_closed(self):
        self.seed()
        status, body = self.request(
            self.app, "GET", "/v1/stations/station-1/movements",
            principal=None, query="product=bad%2Fid&tenant=tenant-b",
        )
        self.assertEqual((status, body["error"]), ("401 Unauthorized", "authentication_required"))
        status, body = self.request(
            self.app, "GET", "/v1/stations/station-2/movements",
            principal=OTHER_STATION, query="product=bad%2Fid",
        )
        self.assertEqual((status, body["error"]), ("403 Forbidden", "station_forbidden"))
        for query in (
            "", "product=diesel&product=petrol", "product=diesel&tenant=tenant-b",
            "product=diesel&after=-1", "product=diesel&after=01",
            "product=diesel&limit=0", "product=diesel&limit=101",
            "product=diesel&limit=1&extra=x",
        ):
            with self.subTest(query=query):
                status, body = self.request(
                    self.app, "GET", "/v1/stations/station-1/movements", query=query,
                )
                self.assertEqual(status, "400 Bad Request")
                self.assertIn("error", body)
        self.assertEqual(
            self.request(
                self.app, "POST", "/v1/stations/station-1/shifts",
                query="product=diesel",
            )[0],
            "405 Method Not Allowed",
        )
        self.assertEqual(
            self.request(self.app, "GET", "/v1/stations/station-1/unknown")[0],
            "404 Not Found",
        )

    def test_scoped_keyset_indexes_are_available_to_query_planner(self):
        self.seed()
        with self.db.transaction():
            self.db.execute("SET LOCAL enable_seqscan = off")
            movement_plan = "\n".join(
                row[0] for row in self.db.execute(
                    "EXPLAIN " + MOVEMENT_PAGE_SQL,
                    ("tenant-a", "station-1", "diesel", 0, 26),
                ).fetchall()
            )
            shift_plan = "\n".join(
                row[0] for row in self.db.execute(
                    "EXPLAIN " + SHIFT_PAGE_SQL,
                    ("tenant-a", "station-1", "diesel", 0, 26),
                ).fetchall()
            )
        self.assertIn("fuelops_movement_scope", movement_plan)
        self.assertIn("fuelops_shift_open_scope", shift_plan)
        self.assertNotIn("Seq Scan on fuelops_stock_movement", movement_plan)
        self.assertNotIn("Seq Scan on fuelops_shift_open", shift_plan)


if __name__ == "__main__":
    unittest.main()
