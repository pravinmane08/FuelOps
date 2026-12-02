"""Synthetic supervisor-only, append-only shift cash correction contracts."""
from io import BytesIO
import json
import sqlite3
import unittest

from identity_adapter import TokenVerificationError, VerifiedIdentityMiddleware
from request_telemetry import RequestTelemetry
from shift_correction_api import application
from stock_api import Principal, StockStore


class ShiftCashCorrectionTests(unittest.TestCase):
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
            "synthetic-other-actor": dict(base, sub="supervisor-c"),
            "synthetic-operator": dict(base, sub="operator-a", role="operator"),
            "synthetic-viewer": dict(base, sub="viewer-a", role="viewer"),
            "synthetic-other-station": dict(base, stations=["station-2"]),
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

    def request(self, method, suffix, *, token="synthetic-a", payload=None,
                key=None, station="station-1", **extra):
        raw = json.dumps(payload).encode() if payload is not None else b""
        env = {
            "REQUEST_METHOD": method,
            "PATH_INFO": "/v1/stations/" + station + "/" + suffix,
            "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(raw)),
            "wsgi.input": BytesIO(raw),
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

    def open_close(self, shift="shift-1", token="synthetic-a"):
        self.assertEqual(self.command("shifts/open", {
            "shift_id": shift, "product": "diesel", "opening_meter_litres": "100.000",
        }, "open-" + shift, token)[0], "201 Created")
        status, close = self.command("shifts/close", {
            "shift_id": shift, "product": "diesel",
            "opening_meter_litres": "100.000", "closing_meter_litres": "110.000",
            "rate_rupees_per_litre": "60.00", "collected_rupees": "590.00",
        }, "close-" + shift, token)
        self.assertEqual(status, "201 Created")
        return close

    @staticmethod
    def correction(shift="shift-1", amount="600.00", reason="cash_count_error"):
        return {
            "shift_id": shift, "corrected_collected_rupees": amount, "reason": reason,
        }

    def test_correction_is_separate_immutable_evidence(self):
        close = self.open_close()
        status, correction = self.command("shifts/correct", self.correction(), "fix-1")
        self.assertEqual(status, "201 Created")
        self.assertEqual(
            (correction["close_id"], correction["original_collected_rupees"],
             correction["corrected_collected_rupees"], correction["delta_rupees"]),
            (close["id"], "590.00", "600.00", "10.00"),
        )
        self.assertEqual(correction["actor"], "supervisor-a")
        self.assertNotIn("idempotency_key", correction)
        self.assertEqual(self.request("GET", "shifts/shift-1/correction",
                                      token="synthetic-viewer"), ("200 OK", correction))
        self.assertEqual(self.request("GET", "shifts/shift-1")[1], close)
        self.assertEqual(self.request("GET", "shifts/shift-1/lifecycle")[1]["close"], close)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM stock_movement").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM shift_cash_correction").fetchone()[0], 1)
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE shift_cash_correction SET reason='entry_error'")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("DELETE FROM shift_cash_correction")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE shift_close SET collected_paise=60000")

    def test_replay_conflict_and_approval_order(self):
        self.open_close()
        first = self.command("shifts/correct", self.correction(), "fix-1")[1]
        self.assertEqual(self.command("shifts/correct", self.correction(), "fix-1"),
                         ("200 OK", first))
        self.assertEqual(self.command("shifts/correct", self.correction(amount="601.00"), "fix-1")[0],
                         "409 Conflict")
        self.assertEqual(self.command("shifts/correct", self.correction(), "fix-1",
                                      "synthetic-other-actor")[1]["error"], "idempotency_conflict")
        self.assertEqual(self.command("shifts/correct", self.correction(), "fix-2")[1]["error"],
                         "shift_already_corrected")
        self.assertEqual(self.command("shifts/approve", {"shift_id": "shift-1"}, "approve-1")[0],
                         "201 Created")
        # An exact replay is still safe after approval; a new correction is not.
        self.assertEqual(self.command("shifts/correct", self.correction(), "fix-1"),
                         ("200 OK", first))
        self.open_close("shift-2")
        self.assertEqual(self.command("shifts/approve", {"shift_id": "shift-2"}, "approve-2")[0],
                         "201 Created")
        self.assertEqual(self.command("shifts/correct", self.correction("shift-2"), "fix-3")[1]["error"],
                         "shift_already_approved")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("""INSERT INTO shift_cash_correction
                (tenant, station, shift_id, close_id, original_paise, corrected_paise,
                 reason, idempotency_key, actor)
                VALUES ('tenant-a', 'station-1', 'shift-2',
                        (SELECT id FROM shift_close WHERE shift_id='shift-2'),
                        59000, 60000, 'entry_error', 'direct', 'supervisor-a')""")

    def test_scope_authorization_and_missing_close_fail_closed(self):
        self.open_close()
        self.assertEqual(self.command("shifts/correct", self.correction(), "fix-1",
                                      "synthetic-operator")[0], "403 Forbidden")
        self.assertEqual(self.command("shifts/correct", self.correction(), "fix-1",
                                      "synthetic-viewer")[0], "403 Forbidden")
        self.assertEqual(self.request("POST", "shifts/correct", token=None,
                                      payload=self.correction(), key="fix-1",
                                      **{"fuelops.principal": Principal(
                                          "tenant-a", "forged", "supervisor",
                                          frozenset(("station-1",)))})[0], "401 Unauthorized")
        self.assertEqual(self.command("shifts/correct", self.correction(), "fix-1",
                                      "synthetic-other-station")[0], "403 Forbidden")
        self.assertEqual(self.command("shifts/correct", self.correction(), "fix-1",
                                      "synthetic-b")[1]["error"], "shift_not_closed")
        self.assertEqual(self.request("GET", "shifts/shift-1/correction",
                                      token="synthetic-b")[0], "404 Not Found")
        self.assertEqual(self.request("GET", "shifts/shift-1/correction",
                                      token="synthetic-other-station")[0], "403 Forbidden")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM shift_cash_correction").fetchone()[0], 0)

    def test_validation_and_database_guards(self):
        self.open_close()
        for payload, key, error in (
            (self.correction(amount="590.00"), "fix-1", "unchanged_cash"),
            (self.correction(amount="-1.00"), "fix-1", "invalid_corrected_collected"),
            (self.correction(amount="1.001"), "fix-1", "invalid_corrected_collected"),
            (self.correction(reason="free-text"), "fix-1", "invalid_reason"),
            (dict(self.correction(), tenant="tenant-b"), "fix-1", "invalid_payload"),
            (self.correction(), None, "invalid_idempotency_key"),
        ):
            with self.subTest(error=error):
                status, body = self.command("shifts/correct", payload, key)
                self.assertEqual((status, body["error"]), ("400 Bad Request", error))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("""INSERT INTO shift_cash_correction
                (tenant, station, shift_id, close_id, original_paise, corrected_paise,
                 reason, idempotency_key, actor)
                VALUES ('tenant-a', 'station-1', 'shift-1',
                        (SELECT id FROM shift_close WHERE shift_id='shift-1'),
                        1, 60000, 'entry_error', 'direct', 'supervisor-a')""")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM shift_cash_correction").fetchone()[0], 0)
        self.assertEqual(self.request("GET", "shifts/shift-1/correction")[0], "404 Not Found")
        self.assertEqual(self.request("DELETE", "shifts/shift-1/correction")[0],
                         "405 Method Not Allowed")

    def test_shift_id_named_correct_and_telemetry_are_safe(self):
        close = self.open_close("correct")
        self.assertEqual(self.request("GET", "shifts/correct")[1], close)
        status, result = self.command("shifts/correct", self.correction("correct", "580.00",
                                                                        "entry_error"), "fix-1")
        self.assertEqual(status, "201 Created")
        self.assertEqual(result["delta_rupees"], "-10.00")
        self.assertEqual(self.request("GET", "shifts/correct/correction")[0], "200 OK")
        encoded = json.dumps(self.events)
        for secret in ("tenant-a", "station-1", "supervisor-a", "synthetic-a", "fix-1"):
            self.assertNotIn(secret, encoded)
        self.assertEqual(self.events[-1]["route"], "shift.correction")
        self.assertEqual(self.events[-2]["route"], "shift.correct")


if __name__ == "__main__":
    unittest.main()
