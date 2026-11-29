"""Synthetic authenticated dashboard read and pagination contracts."""
from io import BytesIO
import json
import sqlite3
import unittest

from dashboard_read_api import application
from identity_adapter import TokenVerificationError, VerifiedIdentityMiddleware
from request_telemetry import RequestTelemetry
from stock_api import Principal, StockStore


class DashboardReadTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.events = []
        base = {
            "iss": "https://issuer.synthetic.invalid", "aud": "fuelops-synthetic",
            "exp": 2000, "sub": "supervisor-a", "tenant": "tenant-a",
            "role": "supervisor", "stations": ["station-1"],
        }
        self.claims = {
            "synthetic-a": base,
            "synthetic-b": dict(base, sub="supervisor-b", tenant="tenant-b"),
            "synthetic-other-station": dict(base, stations=["station-2"]),
            "synthetic-viewer": dict(base, sub="viewer-a", role="viewer"),
        }

        def verify(token):
            if token not in self.claims:
                raise TokenVerificationError()
            return self.claims[token]

        identity = VerifiedIdentityMiddleware(
            application(StockStore(self.db)), verify, base["iss"], base["aud"],
            clock=lambda: 1000,
        )
        self.app = RequestTelemetry(identity, self.events.append)

    def request(self, method, suffix, *, token="synthetic-a", query="",
                payload=None, key=None, station="station-1", **extra):
        raw = json.dumps(payload).encode() if payload is not None else b""
        env = {
            "REQUEST_METHOD": method,
            "PATH_INFO": "/v1/stations/" + station + "/" + suffix,
            "QUERY_STRING": query, "CONTENT_TYPE": "application/json",
            "CONTENT_LENGTH": str(len(raw)), "wsgi.input": BytesIO(raw),
        }
        if token is not None:
            env["HTTP_AUTHORIZATION"] = "Bearer " + token
        if key is not None:
            env["HTTP_IDEMPOTENCY_KEY"] = key
        env.update(extra)
        response = []
        body = b"".join(self.app(
            env, lambda status, headers: response.append((status, headers)),
        ))
        return response[0][0], json.loads(body)

    def command(self, suffix, payload, key, token="synthetic-a"):
        return self.request("POST", suffix, token=token, payload=payload, key=key)

    def movement(self, product, kind, quantity, reference, key, token="synthetic-a"):
        return self.command("movements", {
            "product": product, "kind": kind, "quantity_litres": quantity,
            "reference": reference,
        }, key, token)

    def open_shift(self, shift, product, key, token="synthetic-a"):
        return self.command("shifts/open", {
            "shift_id": shift, "product": product, "opening_meter_litres": "100.000",
        }, key, token)

    def test_movement_keyset_pages_are_scoped_and_read_only(self):
        self.assertEqual(self.movement("diesel", "RECEIPT", "100.000", "delivery-1", "m1")[0],
                         "201 Created")
        self.assertEqual(self.movement("petrol", "RECEIPT", "50.000", "delivery-2", "m2")[0],
                         "201 Created")
        self.assertEqual(self.movement("diesel", "DISPENSE", "10.000", "shift-1", "m3")[0],
                         "201 Created")
        self.assertEqual(self.movement("diesel", "RECEIPT", "25.000", "delivery-3", "m4")[0],
                         "201 Created")
        # Same product and identifiers in another tenant must never enter the page.
        self.assertEqual(self.movement("diesel", "RECEIPT", "999.000", "delivery-1",
                                       "m1", token="synthetic-b")[0], "201 Created")
        before = self.db.execute("SELECT COUNT(*) FROM stock_movement").fetchone()[0]
        status, first = self.request("GET", "movements", token="synthetic-viewer",
                                     query="product=diesel&limit=2")
        self.assertEqual(status, "200 OK")
        self.assertEqual((first["tenant"], first["station"], first["product"], first["limit"]),
                         ("tenant-a", "station-1", "diesel", 2))
        self.assertEqual([item["reference"] for item in first["items"]],
                         ["delivery-1", "shift-1"])
        self.assertEqual(first["next_cursor"], first["items"][-1]["id"])
        self.assertTrue(all("idempotency_key" not in item for item in first["items"]))
        status, second = self.request(
            "GET", "movements", query="product=diesel&limit=2&after=" + str(first["next_cursor"]),
        )
        self.assertEqual(status, "200 OK")
        self.assertEqual([item["reference"] for item in second["items"]], ["delivery-3"])
        self.assertIsNone(second["next_cursor"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM stock_movement").fetchone()[0], before)
        self.assertEqual(self.request("GET", "movements", token="synthetic-b",
                                      query="product=diesel")[1]["items"][0]["quantity_litres"],
                         "999.000")
        self.assertEqual(self.request("GET", "movements", query="product=unknown")[1]["items"], [])

    def test_shift_pages_include_consistent_lifecycle_snapshots(self):
        self.movement("diesel", "RECEIPT", "100.000", "delivery-1", "m1")
        self.assertEqual(self.open_shift("shift-1", "diesel", "o1")[0], "201 Created")
        self.assertEqual(self.open_shift("shift-2", "petrol", "o2")[0], "201 Created")
        self.assertEqual(self.open_shift("shift-3", "diesel", "o3")[0], "201 Created")
        self.assertEqual(self.command("shifts/close", {
            "shift_id": "shift-1", "product": "diesel",
            "opening_meter_litres": "100.000", "closing_meter_litres": "110.000",
            "rate_rupees_per_litre": "60.00", "collected_rupees": "600.00",
        }, "c1")[0], "201 Created")
        self.assertEqual(self.command("shifts/approve", {"shift_id": "shift-1"}, "a1")[0],
                         "201 Created")
        self.assertEqual(self.open_shift("shift-1", "diesel", "o1", token="synthetic-b")[0],
                         "201 Created")
        status, first = self.request("GET", "shifts", query="product=diesel&limit=1")
        self.assertEqual(status, "200 OK")
        item = first["items"][0]
        self.assertEqual((item["shift_id"], item["state"], item["open"]["actor"]),
                         ("shift-1", "APPROVED", "supervisor-a"))
        self.assertEqual(item["close"]["expected_rupees"], "600.00")
        self.assertEqual(item["approval"]["actor"], "supervisor-a")
        self.assertEqual(first["next_cursor"], item["open"]["id"])
        second = self.request("GET", "shifts",
                              query="product=diesel&after=" + str(first["next_cursor"]))[1]
        self.assertEqual([(x["shift_id"], x["state"]) for x in second["items"]],
                         [("shift-3", "OPEN")])
        self.assertIsNone(second["items"][0]["close"])
        self.assertIsNone(second["items"][0]["approval"])
        self.assertIsNone(second["next_cursor"])
        other = self.request("GET", "shifts", token="synthetic-b", query="product=diesel")[1]
        self.assertEqual([(x["shift_id"], x["state"]) for x in other["items"]],
                         [("shift-1", "OPEN")])
        self.assertEqual(self.request("GET", "shifts/shift-1/lifecycle")[0], "200 OK")

    def test_authentication_scope_and_query_validation_fail_closed(self):
        forged = Principal("tenant-b", "forged", "supervisor", frozenset(("station-2",)))
        for suffix in ("movements", "shifts"):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.request("GET", suffix, token=None,
                    query="product=diesel", **{"fuelops.principal": forged})[0], "401 Unauthorized")
                self.assertEqual(self.request("GET", suffix, token="synthetic-other-station",
                    query="product=diesel")[0], "403 Forbidden")
                self.assertEqual(self.request("DELETE", suffix, query="product=diesel")[0],
                                 "405 Method Not Allowed")
                for query in (
                    "", "product=", "product=diesel&product=petrol",
                    "product=diesel&tenant=tenant-b", "product=diesel&actor=forged",
                    "product=diesel&after=-1", "product=diesel&after=01",
                    "product=diesel&after=9999999999999999999",
                    "product=diesel&limit=0", "product=diesel&limit=101",
                    "product=diesel&limit=1&after=0&extra=x",
                    "product=diesel&limit", "product=bad%2Fid", "x" * 513,
                ):
                    with self.subTest(query=query):
                        status, body = self.request("GET", suffix, query=query)
                        self.assertEqual(status, "400 Bad Request")
                        self.assertIn("error", body)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM stock_movement").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM shift_open").fetchone()[0], 0)

    def test_existing_routes_and_telemetry_do_not_expose_query_or_scope(self):
        self.assertEqual(self.movement("diesel", "RECEIPT", "10.000", "delivery-1", "m1")[0],
                         "201 Created")
        self.assertEqual(self.request("GET", "stock/diesel")[1]["balance_litres"], "10.000")
        self.assertEqual(self.request("GET", "movements", query="product=diesel&limit=1")[0],
                         "200 OK")
        self.assertEqual(self.request("GET", "shifts", query="product=diesel")[0], "200 OK")
        self.assertEqual(self.events[-2]["route"], "stock.movement")
        self.assertEqual(self.events[-1]["route"], "shift.list")
        encoded = json.dumps(self.events)
        for value in ("tenant-a", "station-1", "diesel", "synthetic-a", "delivery-1"):
            self.assertNotIn(value, encoded)


if __name__ == "__main__":
    unittest.main()
