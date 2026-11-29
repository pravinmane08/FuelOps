"""Synthetic contract tests for open/close/approval lifecycle."""
from io import BytesIO
import json
import sqlite3
import unittest

from stock_api import Principal, StockStore
from shift_api import application


class LifecycleApiTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.app = application(StockStore(self.db))
        stations = frozenset(("station-1",))
        self.operator = Principal("tenant-a", "operator-1", "operator", stations)
        self.viewer = Principal("tenant-a", "viewer-1", "viewer", stations)
        self.supervisor = Principal("tenant-a", "supervisor-1", "supervisor", stations)
        self.opened = {
            "shift_id": "shift-001", "product": "diesel",
            "opening_meter_litres": "100.000",
        }
        self.closed = dict(
            self.opened, closing_meter_litres="150.000",
            rate_rupees_per_litre="60.00", collected_rupees="3000.00",
        )

    def tearDown(self):
        self.db.close()

    def request(self, method, path, principal=None, payload=None, key=None):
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
        response = []
        body = b"".join(self.app(env, lambda status, headers: response.append((status, headers))))
        return response[0][0], json.loads(body)

    def command(self, name, principal, payload, key):
        return self.request("POST", "/v1/stations/station-1/shifts/" + name,
                            principal, payload, key)

    def open(self, payload=None, key="open-001", principal=None):
        return self.command("open", principal or self.operator,
                            self.opened if payload is None else payload, key)

    def close(self, payload=None, key="close-001", principal=None):
        return self.command("close", principal or self.operator,
                            self.closed if payload is None else payload, key)

    def approve(self, shift_id="shift-001", key="approve-001", principal=None):
        return self.command("approve", principal or self.supervisor,
                            {"shift_id": shift_id}, key)

    def lifecycle(self, shift_id="shift-001", principal=None):
        return self.request("GET", "/v1/stations/station-1/shifts/" + shift_id + "/lifecycle",
                            principal or self.viewer)

    def test_open_close_approve_and_exact_replays(self):
        status, opened = self.open()
        self.assertEqual(status, "201 Created")
        self.assertEqual(opened["opening_meter_litres"], "100.000")
        self.assertEqual(self.open(), ("200 OK", opened))
        status, state = self.lifecycle()
        self.assertEqual((status, state["state"], state["close"], state["approval"]),
                         ("200 OK", "OPEN", None, None))
        status, closed = self.close()
        self.assertEqual(status, "201 Created")
        self.assertEqual(self.close(), ("200 OK", closed))
        self.assertEqual(self.approve(principal=self.operator)[0], "403 Forbidden")
        self.assertEqual(self.approve(principal=self.viewer)[0], "403 Forbidden")
        status, approved = self.approve()
        self.assertEqual(status, "201 Created")
        self.assertEqual(approved["close_id"], closed["id"])
        self.assertEqual(self.approve(), ("200 OK", approved))
        status, state = self.lifecycle()
        self.assertEqual(status, "200 OK")
        self.assertEqual((state["state"], state["open"], state["close"], state["approval"]),
                         ("APPROVED", opened, closed, approved))
        self.assertEqual(self.approve(key="approve-002")[0], "409 Conflict")

    def test_transition_and_open_snapshot_guards(self):
        self.assertEqual(self.close()[1]["error"], "shift_not_open")
        self.assertEqual(self.approve()[1]["error"], "shift_not_closed")
        self.open()
        changed = dict(self.opened, opening_meter_litres="101.000")
        self.assertEqual(self.open(changed)[1]["error"], "idempotency_conflict")
        self.assertEqual(self.open(key="open-002")[1]["error"], "shift_already_open")
        self.assertEqual(self.close(dict(self.closed, product="petrol"))[1]["error"],
                         "shift_open_mismatch")
        self.assertEqual(self.close(dict(self.closed, opening_meter_litres="101.000"))[1]["error"],
                         "shift_open_mismatch")
        self.assertEqual(self.approve()[1]["error"], "shift_not_closed")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM shift_close").fetchone()[0], 0)

    def test_scope_and_database_guards(self):
        self.open()
        self.close()
        self.approve()
        other = Principal("tenant-b", "viewer-2", "viewer", frozenset(("station-1",)))
        self.assertEqual(self.lifecycle(principal=other)[1]["error"], "shift_not_found")
        denied = Principal("tenant-a", "viewer-2", "viewer", frozenset(("station-2",)))
        self.assertEqual(self.lifecycle(principal=denied)[0], "403 Forbidden")
        self.assertEqual(self.approve(principal=Principal(
            "tenant-a", "supervisor-2", "supervisor", frozenset(("station-1",))))[0],
            "409 Conflict")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "shift opens are append-only"):
            self.db.execute("UPDATE shift_open SET actor='changed' WHERE id=1")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "shift approvals are append-only"):
            self.db.execute("DELETE FROM shift_approval WHERE id=1")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "shift_open_required"):
            self.db.execute(
                """INSERT INTO shift_close
                   (tenant, station, shift_id, product, opening_milli, closing_milli,
                    rate_paise, collected_paise, ledger_dispensed_milli, expected_paise,
                    idempotency_key, actor) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                ("tenant-a", "station-1", "missing", "diesel", 0, 0,
                 100, 0, 0, 0, "direct-close", "operator-1"),
            )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "shift_close_required"):
            self.db.execute(
                """INSERT INTO shift_approval
                   (tenant, station, shift_id, close_id, idempotency_key, actor)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                ("tenant-a", "station-1", "missing", 999, "direct-approval", "supervisor-1"),
            )

    def test_validation_and_command_name_as_shift_id(self):
        self.assertEqual(self.open(key=None)[0], "400 Bad Request")
        self.assertEqual(self.open(dict(self.opened, opening_meter_litres="-1"))[0],
                         "400 Bad Request")
        self.assertEqual(self.open(dict(self.opened, extra="bad"))[0], "400 Bad Request")
        self.assertEqual(self.command("approve", self.supervisor, {"shift_id": "shift-001"},
                                      None)[0], "400 Bad Request")
        self.assertEqual(self.command("approve", self.supervisor, {"extra": "bad"},
                                      "approve-001")[0], "400 Bad Request")
        opened = dict(self.opened, shift_id="open")
        closed = dict(self.closed, shift_id="open")
        self.assertEqual(self.open(opened)[0], "201 Created")
        self.assertEqual(self.close(closed)[0], "201 Created")
        self.assertEqual(self.approve("open")[0], "201 Created")
        self.assertEqual(self.request("GET", "/v1/stations/station-1/shifts/open",
                                      self.viewer)[0], "200 OK")
        self.assertEqual(self.lifecycle("open")[1]["state"], "APPROVED")


if __name__ == "__main__":
    unittest.main()
