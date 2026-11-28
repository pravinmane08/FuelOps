"""Synthetic contract tests for stock API v1 (no external services)."""
from io import BytesIO
import json
import sqlite3
import unittest

from stock_api import Principal, StockStore, application


class StockApiTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.store = StockStore(self.db)
        self.app = application(self.store)
        self.operator = Principal("tenant-a", "operator-1", "operator", frozenset(("station-1",)))
        self.viewer = Principal("tenant-a", "viewer-1", "viewer", frozenset(("station-1",)))
        self.payload = {
            "product": "diesel", "kind": "RECEIPT",
            "quantity_litres": "100.125", "reference": "synthetic-delivery-001",
        }

    def tearDown(self):
        self.db.close()

    def request(self, method, path, principal=None, payload=None, key=None,
                content_type="application/json", extra=None):
        raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
        env = {
            "REQUEST_METHOD": method, "PATH_INFO": path,
            "CONTENT_TYPE": content_type, "CONTENT_LENGTH": str(len(raw)),
            "wsgi.input": BytesIO(raw),
        }
        if principal is not None:
            env["fuelops.principal"] = principal
        if key is not None:
            env["HTTP_IDEMPOTENCY_KEY"] = key
        if extra:
            env.update(extra)
        response = []
        body = b"".join(self.app(env, lambda status, headers: response.append((status, headers))))
        return response[0][0], json.loads(body)

    def post(self, payload=None, principal=None, key="delivery-001"):
        return self.request("POST", "/v1/stations/station-1/movements",
                            self.operator if principal is None else principal,
                            self.payload if payload is None else payload, key)

    def test_receipt_dispense_and_balance(self):
        status, receipt = self.post()
        self.assertEqual(status, "201 Created")
        self.assertEqual(receipt["quantity_litres"], "100.125")
        self.assertEqual(receipt["actor"], "operator-1")
        self.assertTrue(receipt["created_at"].endswith("Z"))
        dispense = dict(self.payload, kind="DISPENSE", quantity_litres="30.025",
                        reference="synthetic-meter-001")
        self.assertEqual(self.post(dispense, key="dispense-001")[0], "201 Created")
        status, balance = self.request("GET", "/v1/stations/station-1/stock/diesel", self.viewer)
        self.assertEqual(status, "200 OK")
        self.assertEqual(balance["balance_litres"], "70.100")

    def test_idempotent_replay_and_conflict(self):
        status, first = self.post()
        self.assertEqual(status, "201 Created")
        status, replay = self.post()
        self.assertEqual(status, "200 OK")
        self.assertEqual(first, replay)
        changed = dict(self.payload, quantity_litres="99.000")
        self.assertEqual(self.post(changed)[0], "409 Conflict")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM stock_movement").fetchone()[0], 1)

    def test_insufficient_stock_does_not_append(self):
        dispense = dict(self.payload, kind="DISPENSE")
        status, body = self.post(dispense)
        self.assertEqual((status, body["error"]), ("409 Conflict", "insufficient_stock"))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM stock_movement").fetchone()[0], 0)

    def test_tenant_and_station_isolation(self):
        self.post()
        other = Principal("tenant-b", "operator-2", "operator", frozenset(("station-1",)))
        status, body = self.request("GET", "/v1/stations/station-1/stock/diesel", other)
        self.assertEqual((status, body["balance_litres"]), ("200 OK", "0.000"))
        self.assertEqual(self.post(principal=other)[0], "201 Created")
        denied = Principal("tenant-a", "operator-1", "operator", frozenset(("station-2",)))
        self.assertEqual(self.post(principal=denied)[0], "403 Forbidden")
        self.assertEqual(self.request("GET", "/v1/stations/station-2/stock/diesel", self.viewer)[0],
                         "403 Forbidden")

    def test_authentication_and_role_enforcement(self):
        status, body = self.request("GET", "/v1/stations/station-1/stock/diesel",
                                    extra={"HTTP_X_TENANT": "tenant-a", "HTTP_X_ROLE": "operator"})
        self.assertEqual((status, body["error"]), ("401 Unauthorized", "authentication_required"))
        self.assertEqual(self.post(principal=self.viewer)[0], "403 Forbidden")
        unknown = Principal("tenant-a", "actor", "unknown", frozenset(("station-1",)))
        self.assertEqual(self.post(principal=unknown)[0], "403 Forbidden")

    def test_validation(self):
        for value in ("0", "-1", "1.0001", "NaN", "1e3", 1.5, None):
            with self.subTest(value=value):
                self.assertEqual(self.post(dict(self.payload, quantity_litres=value))[0],
                                 "400 Bad Request")
        self.assertEqual(self.post(dict(self.payload, kind="ADJUSTMENT"))[0], "400 Bad Request")
        self.assertEqual(self.post(key=None)[0], "400 Bad Request")
        self.assertEqual(self.post(dict(self.payload, extra="unexpected"))[0], "400 Bad Request")
        self.assertEqual(self.request("POST", "/v1/stations/station-1/movements",
                                      self.operator, self.payload, "key",
                                      content_type="text/plain")[0], "415 Unsupported Media Type")

    def test_append_only_database_guards(self):
        self.post()
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE stock_movement SET actor='changed' WHERE id=1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("DELETE FROM stock_movement WHERE id=1")
        self.assertEqual(self.db.execute("SELECT actor FROM stock_movement").fetchone()[0],
                         "operator-1")

    def test_key_is_scoped_to_station_and_actor(self):
        self.post()
        other_actor = Principal("tenant-a", "operator-2", "operator", frozenset(("station-1",)))
        self.assertEqual(self.post(principal=other_actor)[0], "409 Conflict")
        other_station = Principal("tenant-a", "operator-1", "operator", frozenset(("station-2",)))
        status, _ = self.request("POST", "/v1/stations/station-2/movements",
                                 other_station, self.payload, "delivery-001")
        self.assertEqual(status, "201 Created")


if __name__ == "__main__":
    unittest.main()
