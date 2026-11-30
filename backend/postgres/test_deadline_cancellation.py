"""Driver-independent deadline watchdog contracts; synthetic connections only."""
import threading
import time
import unittest

from postgres.deadline_cancellation import CANCEL_TIMEOUT_SECONDS
from postgres.request_deadline import RequestDeadline
from postgres.test_transaction_retry import FakeConnection, SqlStateError
from postgres.transaction_retry import run_command_transaction, run_read_transaction
from stock_api import ApiError


class BlockingConnection(FakeConnection):
    def __init__(self, *, fail_cancel=False):
        super().__init__()
        self.cancelled = threading.Event()
        self.calls = []
        self.fail_cancel = fail_cancel

    def cancel_safe(self, *, timeout):
        self.calls.append((timeout, self.info.transaction_status.name))
        self.cancelled.set()
        if self.fail_cancel:
            raise RuntimeError("synthetic driver secret")

    def blocked_statement(self):
        if not self.cancelled.wait(2):
            raise AssertionError("watchdog did not fire")
        raise SqlStateError("57014")


class DeadlineCancellationTests(unittest.TestCase):
    def test_blocking_command_and_read_cancel_once_and_fail_closed(self):
        for runner in (run_command_transaction, run_read_transaction):
            with self.subTest(runner=runner.__name__):
                db = BlockingConnection()
                with self.assertRaises(ApiError) as caught:
                    runner(db, db.blocked_statement, deadline=RequestDeadline(0.03))
                self.assertEqual((caught.exception.status, caught.exception.code),
                                 (503, "request_deadline_exceeded"))
                self.assertEqual(db.calls, [(CANCEL_TIMEOUT_SECONDS, "INTRANS")])
                self.assertEqual(db.entries, 1)
                self.assertEqual(db.info.transaction_status.name, "IDLE")

    def test_cancel_failure_is_secret_safe_and_not_retried(self):
        db = BlockingConnection(fail_cancel=True)
        with self.assertRaises(ApiError) as caught:
            run_command_transaction(db, db.blocked_statement,
                                    deadline=RequestDeadline(0.03))
        self.assertEqual(caught.exception.code, "request_deadline_exceeded")
        self.assertNotIn("secret", str(caught.exception))
        self.assertEqual(db.entries, 1)
        self.assertEqual(len(db.calls), 1)

    def test_completed_work_cannot_cancel_a_later_transaction(self):
        db = BlockingConnection()
        self.assertEqual(run_command_transaction(
            db, lambda: "fact", deadline=RequestDeadline(0.05)), "fact")
        time.sleep(0.08)
        self.assertEqual(db.calls, [])
        self.assertEqual(run_read_transaction(db, lambda: "read"), "read")
        self.assertEqual(db.calls, [])

    def test_missing_driver_cancellation_is_rejected_before_sql(self):
        db = FakeConnection()
        db.cancel_safe = None
        with self.assertRaisesRegex(RuntimeError, "cancellation_unsupported"):
            run_read_transaction(db, lambda: self.fail("read ran"),
                                 deadline=RequestDeadline(1))
        self.assertEqual(db.info.transaction_status.name, "IDLE")
        self.assertEqual(db.settings, [])


if __name__ == "__main__":
    unittest.main()
