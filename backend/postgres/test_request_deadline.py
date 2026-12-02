"""Synthetic cooperative request-budget contracts; no live database."""
import time
import unittest
from contextlib import contextmanager

from postgres.connection_pool import SyntheticConnectionPool
from postgres.correction_gateway import application
from postgres.request_deadline import RequestDeadline
from postgres.test_correction_gateway import (
    AUDIENCE, GatewayRequests, ISSUER, READ, verify,
)
from postgres.test_transaction_retry import (
    FakeConnection, SqlStateError, TIMEOUT_SQL,
    run_command_transaction, run_read_transaction,
)
from stock_api import ApiError


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class RequestDeadlineTests(GatewayRequests, unittest.TestCase):
    def assert_deadline(self, caught):
        self.assertEqual((caught.exception.status, caught.exception.code),
                         (503, "request_deadline_exceeded"))

    def test_configuration_and_submillisecond_budget(self):
        for value in (0, -1, True, float("nan"), float("inf"), 31):
            with self.subTest(value=value), self.assertRaises(ValueError):
                RequestDeadline(value)
        clock = Clock()
        deadline = RequestDeadline(1, clock=clock)
        clock.now = 0.9995
        with self.assertRaises(ApiError) as caught:
            deadline.milliseconds(5000)
        self.assert_deadline(caught)

    def test_remaining_budget_tightens_sql_and_expires_before_commit(self):
        clock = Clock()
        deadline = RequestDeadline(2.5, clock=clock)
        db = FakeConnection()
        def operation():
            clock.now = 2.5
            return "must not commit"
        with self.assertRaises(ApiError) as caught:
            run_command_transaction(db, operation, deadline=deadline)
        self.assert_deadline(caught)
        self.assertEqual(db.settings, [(TIMEOUT_SQL, ("1000ms", "2500ms"))])
        self.assertEqual(db.info.transaction_status.name, "IDLE")

    def test_retry_delay_cannot_outlive_budget_and_read_is_not_retried(self):
        clock = Clock()
        deadline = RequestDeadline(0.005, clock=clock)
        db = FakeConnection()
        delays = []
        def abort():
            raise SqlStateError("40001")
        with self.assertRaises(ApiError) as caught:
            run_command_transaction(db, abort, sleep=delays.append, deadline=deadline)
        self.assert_deadline(caught)
        self.assertEqual((db.entries, delays), (1, []))
        clock.now = 0.005
        with self.assertRaises(ApiError) as caught:
            run_read_transaction(db, lambda: self.fail("expired read ran"), deadline=deadline)
        self.assert_deadline(caught)
        self.assertEqual(db.entries, 1)

    def test_pool_wait_uses_request_budget_not_longer_capacity_timeout(self):
        db = FakeConnection()
        db.closed = False
        db.broken = False
        db.close = lambda: setattr(db, "closed", True)
        pool = SyntheticConnectionPool(lambda **_: db, max_size=1, acquire_timeout=1)
        try:
            with pool.lease():
                started = time.monotonic()
                with self.assertRaises(ApiError) as caught:
                    with pool.lease(deadline=RequestDeadline(0.02)):
                        self.fail("saturated pool leased a connection")
                self.assert_deadline(caught)
                self.assertLess(time.monotonic() - started, 0.5)
        finally:
            pool.close()

    def test_gateway_starts_budget_after_authorization_and_checks_after_acquisition(self):
        clock = Clock()
        seen = []
        events = []
        @contextmanager
        def scope(*, deadline):
            seen.append(deadline)
            clock.now = 1
            yield object()
        app = application(scope, verify, ISSUER, AUDIENCE, events.append,
                          identity_clock=lambda: 1000, request_timeout=1,
                          deadline_clock=clock)
        denied, _ = self.request(app, "GET", READ, token="bad-token")
        self.assertEqual(denied[0], "401 Unauthorized")
        self.assertEqual(seen, [])
        response, body = self.request(app, "GET", READ)
        self.assertEqual((response[0], body), (
            "503 Service Unavailable", {"error": "request_deadline_exceeded"},
        ))
        self.assertEqual(len(seen), 1)
        self.assertEqual([event["status"] for event in events], [401, 503])

    def test_gateway_rejects_invalid_trusted_budget_at_composition(self):
        with self.assertRaises(ValueError):
            application(lambda **_: None, verify, ISSUER, AUDIENCE, lambda _: None,
                        request_timeout=0)


if __name__ == "__main__":
    unittest.main()
