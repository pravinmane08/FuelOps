"""Driver-independent contracts for the synthetic command retry boundary."""
from contextlib import contextmanager
from types import SimpleNamespace
import unittest

from postgres.transaction_retry import (
    LOCK_TIMEOUT, STATEMENT_TIMEOUT, TIMEOUT_SQL,
    run_command_transaction, run_read_transaction,
)
from stock_api import ApiError


class SqlStateError(Exception):
    def __init__(self, sqlstate):
        super().__init__("synthetic database error")
        self.sqlstate = sqlstate


class FakeConnection:
    def __init__(self, commit_states=(), status="IDLE"):
        self.info = SimpleNamespace(
            transaction_status=SimpleNamespace(name=status),
        )
        self.commit_states = list(commit_states)
        self.entries = 0
        self.settings = []
        self.closed = False
        self.broken = False

    def close(self):
        self.closed = True

    def cancel_safe(self, *, timeout):
        self.cancel_timeout = timeout

    def execute(self, query, params):
        self.setting_status = self.info.transaction_status.name
        self.settings.append((query, params))

    @contextmanager
    def transaction(self):
        self.entries += 1
        self.info.transaction_status = SimpleNamespace(name="INTRANS")
        try:
            yield
            if self.commit_states:
                state = self.commit_states.pop(0)
                if state:
                    if isinstance(state, BaseException):
                        raise state
                    raise SqlStateError(state)
        finally:
            self.info.transaction_status = SimpleNamespace(name="IDLE")


class CommandTransactionTests(unittest.TestCase):
    def test_aborted_attempt_restarts_whole_operation(self):
        for state in ("40001", "40P01"):
            with self.subTest(state=state):
                db = FakeConnection()
                calls, delays = [], []

                def operation():
                    calls.append("lock-and-recheck")
                    if len(calls) == 1:
                        raise SqlStateError(state)
                    return "original-fact"

                self.assertEqual(
                    run_command_transaction(db, operation, sleep=delays.append),
                    "original-fact",
                )
                self.assertEqual(db.entries, 2)
                self.assertEqual(calls, ["lock-and-recheck"] * 2)
                self.assertEqual(delays, [0.01])
                self.assertEqual(db.info.transaction_status.name, "IDLE")

    def test_commit_failure_is_retried_in_a_new_transaction(self):
        db = FakeConnection(commit_states=("40001", None))
        calls, delays = [], []
        result = run_command_transaction(
            db, lambda: calls.append("attempt") or "fact", sleep=delays.append,
        )
        self.assertEqual(result, "fact")
        self.assertEqual(calls, ["attempt", "attempt"])
        self.assertEqual(db.entries, 2)
        self.assertEqual(delays, [0.01])

    def test_ambiguous_commit_is_not_retried_and_discards_connection(self):
        for error in (SqlStateError("08006"), OSError("synthetic driver secret")):
            with self.subTest(error=type(error).__name__):
                db = FakeConnection(commit_states=(error,))
                if isinstance(error, OSError):
                    db.broken = True
                calls, delays = [], []
                with self.assertRaises(ApiError) as caught:
                    run_command_transaction(
                        db, lambda: calls.append("command") or "fact",
                        sleep=delays.append,
                    )
                self.assertEqual((caught.exception.status, caught.exception.code),
                                 (503, "commit_outcome_unknown"))
                self.assertEqual(calls, ["command"])
                self.assertEqual(delays, [])
                self.assertEqual(db.entries, 1)
                self.assertTrue(db.closed)
                self.assertNotIn("secret", str(caught.exception))

    def test_transport_error_before_commit_is_not_misclassified(self):
        db = FakeConnection()
        with self.assertRaises(SqlStateError):
            run_command_transaction(db, lambda: (_ for _ in ()).throw(
                SqlStateError("08006")))
        self.assertEqual(db.entries, 1)
        self.assertFalse(db.closed)

    def test_non_transport_commit_error_is_not_ambiguous(self):
        db = FakeConnection(commit_states=("23505",))
        with self.assertRaises(SqlStateError):
            run_command_transaction(db, lambda: "fact")
        self.assertFalse(db.closed)
        self.assertEqual(db.entries, 1)

    def test_exhaustion_is_bounded_and_does_not_expose_driver_error(self):
        db = FakeConnection()
        delays = []

        def operation():
            raise SqlStateError("40P01")

        with self.assertRaises(ApiError) as caught:
            run_command_transaction(db, operation, sleep=delays.append)
        self.assertEqual((caught.exception.status, caught.exception.code),
                         (503, "transaction_retry_exhausted"))
        self.assertEqual(db.entries, 3)
        self.assertEqual(delays, [0.01, 0.02])
        self.assertEqual(db.info.transaction_status.name, "IDLE")

    def test_non_retryable_and_domain_errors_are_not_retried(self):
        for error in (OSError("connection lost"),
                      ApiError(409, "idempotency_conflict")):
            with self.subTest(error=type(error).__name__):
                db = FakeConnection()
                delays = []

                def operation():
                    raise error

                with self.assertRaises(type(error)):
                    run_command_transaction(db, operation, sleep=delays.append)
                self.assertEqual(db.entries, 1)
                self.assertEqual(delays, [])

    def test_transaction_local_bounds_apply_to_each_attempt_and_read(self):
        db = FakeConnection(commit_states=("40001", None))
        self.assertEqual(
            run_command_transaction(db, lambda: "fact", sleep=lambda _: None),
            "fact",
        )
        self.assertEqual(db.settings, [
            (TIMEOUT_SQL, (LOCK_TIMEOUT, STATEMENT_TIMEOUT)),
            (TIMEOUT_SQL, (LOCK_TIMEOUT, STATEMENT_TIMEOUT)),
        ])
        self.assertIn("true", TIMEOUT_SQL)
        self.assertEqual(run_read_transaction(db, lambda: "read"), "read")
        self.assertEqual(db.settings[-1], (TIMEOUT_SQL, (LOCK_TIMEOUT, STATEMENT_TIMEOUT)))
        self.assertEqual(db.setting_status, "INTRANS")
        self.assertEqual(db.info.transaction_status.name, "IDLE")

    def test_lock_and_statement_timeouts_fail_closed_without_retry(self):
        for state, code in (("55P03", "transaction_lock_timeout"),
                            ("57014", "transaction_statement_timeout")):
            for runner in (run_command_transaction, run_read_transaction):
                with self.subTest(state=state, runner=runner.__name__):
                    db = FakeConnection()
                    def operation():
                        raise SqlStateError(state)
                    with self.assertRaises(ApiError) as caught:
                        runner(db, operation)
                    self.assertEqual((caught.exception.status, caught.exception.code),
                                     (503, code))
                    self.assertEqual(db.entries, 1)
                    self.assertEqual(db.info.transaction_status.name, "IDLE")
                    self.assertNotIn("synthetic database error", str(caught.exception))

    def test_non_idle_connection_is_rejected_before_start(self):
        for status in ("INTRANS", "INERROR", "UNKNOWN"):
            with self.subTest(status=status):
                db = FakeConnection(status=status)
                for runner in (run_command_transaction, run_read_transaction):
                    with self.assertRaisesRegex(RuntimeError, "correction_connection_not_idle"):
                        runner(db, lambda: None)
                self.assertEqual(db.entries, 0)


if __name__ == "__main__":
    unittest.main()
