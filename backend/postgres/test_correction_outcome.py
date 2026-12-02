"""Driver-independent synthetic correction outcome lookup contracts."""
from contextlib import contextmanager
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace
import json
import unittest

from postgres.correction_api import application
from stock_api import Principal

PATH = "/v1/stations/station-1/shifts/shift-1/correction/outcome"
PRINCIPAL = Principal("tenant-a", "supervisor-a", "supervisor", frozenset(("station-1",)))


class ReadConnection:
    def __init__(self, row=None):
        self.row = row
        self.info = SimpleNamespace(transaction_status=SimpleNamespace(name="IDLE"))
        self.calls = []

    @contextmanager
    def transaction(self):
        self.info.transaction_status = SimpleNamespace(name="INTRANS")
        try:
            yield
        finally:
            self.info.transaction_status = SimpleNamespace(name="IDLE")

    def execute(self, query, params):
        self.calls.append((query, params))
        if "set_config" in query:
            return SimpleNamespace(fetchone=lambda: None)
        if "FROM fuelops_shift_cash_correction" not in query:
            raise AssertionError("outcome lookup must not write")
        return SimpleNamespace(fetchone=lambda: self.row)


def request(db, *, principal=PRINCIPAL, key="fix-1", method="GET", path=PATH):
    env = {"REQUEST_METHOD": method, "PATH_INFO": path,
           "wsgi.input": BytesIO(b""), "fuelops.principal": principal}
    if key is not None:
        env["HTTP_IDEMPOTENCY_KEY"] = key
    response = []
    body = b"".join(application(db)(
        env, lambda status, headers: response.append((status, headers)),
    ))
    return response[0][0], json.loads(body)


class CorrectionOutcomeTests(unittest.TestCase):
    def test_observes_only_scoped_immutable_fact(self):
        row = (7, "tenant-a", "station-1", "shift-1", 59000, 60000,
               "cash_count_error", "supervisor-a",
               datetime(2026, 11, 30, tzinfo=timezone.utc))
        db = ReadConnection(row)
        status, fact = request(db)
        self.assertEqual(status, "200 OK")
        self.assertEqual((fact["id"], fact["delta_rupees"]), (7, "10.00"))
        self.assertNotIn("idempotency_key", fact)
        self.assertEqual(db.calls[-1][1], ("tenant-a", "station-1", "fix-1"))
        self.assertIn("idempotency_key = %s", db.calls[-1][0])
        self.assertEqual(db.info.transaction_status.name, "IDLE")

    def test_absence_conflict_and_authorization_fail_closed(self):
        db = ReadConnection()
        self.assertEqual(request(db), (
            "404 Not Found", {"error": "correction_outcome_not_found"},
        ))
        self.assertEqual(request(db, key=None)[1]["error"], "invalid_idempotency_key")
        viewer = Principal("tenant-a", "viewer-a", "viewer", frozenset(("station-1",)))
        before = len(db.calls)
        self.assertEqual(request(db, principal=viewer)[0], "403 Forbidden")
        self.assertEqual(request(db, method="POST")[0], "405 Method Not Allowed")
        self.assertEqual(len(db.calls), before)
        db.row = (7, "tenant-a", "station-1", "shift-2", 59000, 60000,
                  "cash_count_error", "supervisor-a",
                  datetime(2026, 11, 30, tzinfo=timezone.utc))
        self.assertEqual(request(db)[1]["error"], "idempotency_conflict")
        db.row = (7, "tenant-a", "station-1", "shift-1", 59000, 60000,
                  "cash_count_error", "supervisor-b",
                  datetime(2026, 11, 30, tzinfo=timezone.utc))
        self.assertEqual(request(db)[1]["error"], "idempotency_conflict")


if __name__ == "__main__":
    unittest.main()
