"""Synthetic contract tests for immutable shift-close reconciliation."""
from io import BytesIO
import json
import sqlite3
import unittest

from stock_api import Principal, StockStore
from shift_api import application


class ShiftApiTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.app = application(StockStore(self.db))
        self.operator = Principal("tenant-a", "operator-1", "operator", frozenset(("station-1",)))
        self.viewer = Principal("tenant-a", "viewer-1", "viewer", frozenset(("station-1",)))
        self.payload = {
            "shift_id": "shift-001", "product": "diesel",
            "opening_meter_litres": "100.000", "closing_meter_litres": "150.000",
            "rate_rupees_per_litre": "60.00", "collected_rupees": "2990.00",
        }
        self.assertEqual(self.open()[0], "201 Created")

    def tearDown(self):
        self.db.close()

    def request(self, method, path, principal=None, payload=None, key=None, extra=None):
        raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
        env = {
            "REQUEST_METHOD": method, "PATH_INFO": path,
            "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(raw)),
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

    def open(self, payload=None, key="open-001", principal=None):
        source = self.payload if payload is None else payload
        opened = {field: source[field] for field in
                  ("shift_id", "product", "opening_meter_litres")}
        return self.request("POST", "/v1/stations/station-1/shifts/open",
                            self.operator if principal is None else principal, opened, key)

    def close(self, payload=None, key="close-001", principal=None):
        return self.request("POST", "/v1/stations/station-1/shifts/close",
                            self.operator if principal is None else principal,
                            self.payload if payload is None else payload, key)

    def movement(self, kind, quantity, key):
        return self.request("POST", "/v1/stations/station-1/movements", self.operator, {
            "product": "diesel", "kind": kind, "quantity_litres": quantity,
            "reference": "shift-001",
        }, key)

    def test_close_reconciles_meter_ledger_and_cash(self):
        self.assertEqual(self.movement("RECEIPT", "100.000", "receipt-001")[0], "201 Created")
        self.assertEqual(self.movement("DISPENSE", "45.000", "dispense-001")[0], "201 Created")
        status, result = self.close()
        self.assertEqual(status, "201 Created")
        self.assertEqual(result["meter_volume_litres"], "50.000")
        self.assertEqual(result["ledger_dispensed_litres"], "45.000")
        self.assertEqual(result["volume_variance_litres"], "5.000")
        self.assertEqual(result["expected_rupees"], "3000.00")
        self.assertEqual(result["cash_variance_rupees"], "-10.00")
        self.assertEqual(result["actor"], "operator-1")
        self.assertTrue(result["created_at"].endswith("Z"))
        status, read = self.request("GET", "/v1/stations/station-1/shifts/shift-001", self.viewer)
        self.assertEqual((status, read), ("200 OK", result))

    def test_closed_shift_rejects_late_dispense_but_replays_prior_writes(self):
        self.assertEqual(self.movement("RECEIPT", "100.000", "receipt-001")[0], "201 Created")
        status, movement = self.movement("DISPENSE", "10.000", "dispense-001")
        self.assertEqual(status, "201 Created")
        status, first = self.close()
        self.assertEqual(status, "201 Created")
        self.assertEqual(first["ledger_dispensed_litres"], "10.000")
        status, replay = self.close()
        self.assertEqual((status, replay), ("200 OK", first))
        self.assertEqual(self.movement("DISPENSE", "10.000", "dispense-001"),
                         ("200 OK", movement))
        status, body = self.movement("DISPENSE", "1.000", "dispense-002")
        self.assertEqual((status, body["error"]), ("409 Conflict", "shift_already_closed"))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM stock_movement").fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM shift_close").fetchone()[0], 1)

    def test_closed_shift_guard_is_scoped_and_applies_to_direct_inserts(self):
        self.close()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "shift_already_closed"):
            self.db.execute(
                """INSERT INTO stock_movement
                   (tenant, station, product, kind, quantity_milli, reference,
                    idempotency_key, actor) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                ("tenant-a", "station-1", "petrol", "DISPENSE", 1000,
                 "shift-001", "direct-001", "operator-1"),
            )
        # A receipt is not a shift ledger movement, and another tenant's
        # shift with the same ID is independent.
        self.assertEqual(self.movement("RECEIPT", "10.000", "receipt-001")[0], "201 Created")
        other = Principal("tenant-b", "operator-2", "operator", frozenset(("station-1",)))
        status, _ = self.request("POST", "/v1/stations/station-1/movements", other, {
            "product": "diesel", "kind": "RECEIPT", "quantity_litres": "10.000",
            "reference": "shift-001",
        }, "receipt-001")
        self.assertEqual(status, "201 Created")
        status, _ = self.request("POST", "/v1/stations/station-1/movements", other, {
            "product": "diesel", "kind": "DISPENSE", "quantity_litres": "1.000",
            "reference": "shift-001",
        }, "dispense-001")
        self.assertEqual(status, "201 Created")

    def test_idempotency_conflict_and_unique_shift(self):
        self.close()
        status, body = self.close(dict(self.payload, collected_rupees="3000.00"))
        self.assertEqual((status, body["error"]), ("409 Conflict", "idempotency_conflict"))
        status, body = self.close(key="close-002")
        self.assertEqual((status, body["error"]), ("409 Conflict", "shift_already_closed"))
        other = Principal("tenant-a", "operator-2", "operator", frozenset(("station-1",)))
        self.assertEqual(self.close(principal=other)[0], "409 Conflict")

    def test_tenant_station_and_role_isolation(self):
        self.close()
        other = Principal("tenant-b", "operator-2", "operator", frozenset(("station-1",)))
        status, body = self.request("GET", "/v1/stations/station-1/shifts/shift-001", other)
        self.assertEqual((status, body["error"]), ("404 Not Found", "shift_not_found"))
        self.assertEqual(self.open(key="open-other", principal=other)[0], "201 Created")
        self.assertEqual(self.close(principal=other)[0], "201 Created")
        denied = Principal("tenant-a", "operator-1", "operator", frozenset(("station-2",)))
        self.assertEqual(self.close(principal=denied)[0], "403 Forbidden")
        self.assertEqual(self.close(principal=self.viewer)[0], "403 Forbidden")
        status, body = self.request("GET", "/v1/stations/station-1/shifts/shift-001",
                                    extra={"HTTP_X_TENANT": "tenant-a", "HTTP_X_ROLE": "operator"})
        self.assertEqual((status, body["error"]), ("401 Unauthorized", "authentication_required"))

    def test_validation(self):
        for field, value in (
            ("opening_meter_litres", "-1"), ("closing_meter_litres", "99.999"),
            ("closing_meter_litres", "150.0001"), ("rate_rupees_per_litre", "0"),
            ("rate_rupees_per_litre", "1.001"), ("collected_rupees", "-1"),
            ("collected_rupees", 10), ("shift_id", "../bad"), ("product", ""),
        ):
            with self.subTest(field=field, value=value):
                self.assertEqual(self.close(dict(self.payload, **{field: value}))[0], "400 Bad Request")
        self.assertEqual(self.close(key=None)[0], "400 Bad Request")
        self.assertEqual(self.close(dict(self.payload, extra="unexpected"))[0], "400 Bad Request")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM shift_close").fetchone()[0], 0)

    def test_half_up_paise_rounding_and_zero_volume(self):
        small = dict(self.payload, opening_meter_litres="0", closing_meter_litres="0.005",
                     rate_rupees_per_litre="1.00", collected_rupees="0.01")
        small = dict(small, shift_id="shift-small")
        self.assertEqual(self.open(small, key="open-small")[0], "201 Created")
        status, body = self.close(small)
        self.assertEqual(status, "201 Created")
        self.assertEqual(body["expected_rupees"], "0.01")
        self.assertEqual(body["cash_variance_rupees"], "0.00")
        zero = dict(small, shift_id="shift-002", closing_meter_litres="0")
        self.assertEqual(self.open(zero, key="open-002")[0], "201 Created")
        status, body = self.close(zero, key="close-002")
        self.assertEqual(status, "201 Created")
        self.assertEqual(body["meter_volume_litres"], "0.000")
        self.assertEqual(body["expected_rupees"], "0.00")

    def test_append_only_guards(self):
        self.close()
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE shift_close SET actor='changed' WHERE id=1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("DELETE FROM shift_close WHERE id=1")
        self.assertEqual(self.db.execute("SELECT actor FROM shift_close").fetchone()[0], "operator-1")

    def test_routes_and_stock_api_composition(self):
        # The command path and a valid shift ID may both be "close";
        # dispatch by method so the stored resource remains readable.
        self.assertEqual(self.request("GET", "/v1/stations/station-1/shifts/close",
                                      self.viewer)[0], "404 Not Found")
        self.assertEqual(self.open(dict(self.payload, shift_id="close"),
                                   key="open-close")[0], "201 Created")
        status, created = self.close(dict(self.payload, shift_id="close"))
        self.assertEqual(status, "201 Created")
        status, read = self.request("GET", "/v1/stations/station-1/shifts/close", self.viewer)
        self.assertEqual((status, read), ("200 OK", created))
        self.assertEqual(self.request("POST", "/v1/stations/station-1/shifts/other",
                                      self.operator)[0], "405 Method Not Allowed")
        self.assertEqual(self.request("GET", "/v1/stations/station-1/shifts/missing",
                                      self.viewer)[0], "404 Not Found")
        status, body = self.request("GET", "/v1/stations/station-1/stock/diesel", self.viewer)
        self.assertEqual((status, body["balance_litres"]), ("200 OK", "0.000"))


if __name__ == "__main__":
    unittest.main()
