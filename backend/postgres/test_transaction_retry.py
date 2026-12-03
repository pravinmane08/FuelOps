import unittest

from postgres.transaction_retry import run_transaction


class PgError(Exception):
    def __init__(self, sqlstate):
        super().__init__("synthetic database error")
        self.sqlstate = sqlstate


class FakeConnection:
    def __init__(self):
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, kind, value, traceback):
        if kind is None:
            self.committed = True
        else:
            self.rolled_back = True
        return False

    def close(self):
        self.closed = True


class TransactionRetryTests(unittest.TestCase):
    def test_deadlock_rolls_back_then_retries_on_fresh_connection(self):
        connections = []
        delays = []
        calls = []

        def connect():
            item = FakeConnection()
            connections.append(item)
            return item

        def operation(connection):
            calls.append(connection)
            if len(calls) == 1:
                raise PgError("40P01")
            return "committed"

        result = run_transaction(
            connect, operation, timeout_seconds=1,
            random_uniform=lambda low, high: high,
            sleep=delays.append,
        )
        self.assertEqual(result, "committed")
        self.assertEqual(len(connections), 2)
        self.assertIsNot(connections[0], connections[1])
        self.assertTrue(connections[0].rolled_back)
        self.assertTrue(connections[1].committed)
        self.assertTrue(all(item.closed for item in connections))
        self.assertEqual(delays, [0.025])

    def test_serialization_failure_retries_but_stops_after_three_attempts(self):
        connections = []

        def connect():
            item = FakeConnection()
            connections.append(item)
            return item

        def operation(_connection):
            raise PgError("40001")

        with self.assertRaises(PgError):
            run_transaction(connect, operation, timeout_seconds=1,
                            random_uniform=lambda low, high: 0, sleep=lambda _: None)
        self.assertEqual(len(connections), 3)
        self.assertTrue(all(item.rolled_back and item.closed for item in connections))

    def test_non_retryable_sqlstate_fails_immediately(self):
        connections = []

        def connect():
            item = FakeConnection()
            connections.append(item)
            return item

        with self.assertRaises(PgError):
            run_transaction(connect, lambda _c: (_ for _ in ()).throw(PgError("23505")),
                            timeout_seconds=1, sleep=lambda _: self.fail("must not sleep"))
        self.assertEqual(len(connections), 1)
        self.assertTrue(connections[0].rolled_back)

    def test_deadline_prevents_sleep_and_another_attempt(self):
        now = [0.0]
        connections = []

        def connect():
            item = FakeConnection()
            connections.append(item)
            return item

        def operation(_connection):
            now[0] = 0.99
            raise PgError("40P01")

        with self.assertRaises(PgError):
            run_transaction(connect, operation, timeout_seconds=1,
                            monotonic=lambda: now[0],
                            random_uniform=lambda low, high: 0.025,
                            sleep=lambda _: self.fail("deadline must suppress sleep"))
        self.assertEqual(len(connections), 1)

    def test_successful_callback_finishing_after_deadline_is_rolled_back(self):
        now = [0.0]
        connections = []

        def connect():
            item = FakeConnection()
            connections.append(item)
            return item

        def operation(_connection):
            now[0] = 1.01
            return "too late"

        with self.assertRaises(TimeoutError):
            run_transaction(connect, operation, timeout_seconds=1,
                            monotonic=lambda: now[0])
        self.assertEqual(len(connections), 1)
        self.assertTrue(connections[0].rolled_back)
        self.assertFalse(connections[0].committed)
        self.assertTrue(connections[0].closed)

    def test_connection_acquisition_finishing_after_deadline_skips_callback(self):
        now = [0.0]
        connections = []
        calls = []

        def connect():
            now[0] = 1.01
            item = FakeConnection()
            connections.append(item)
            return item

        def operation(_connection):
            calls.append("operation")
            return "must not run"

        with self.assertRaises(TimeoutError):
            run_transaction(connect, operation, timeout_seconds=1,
                            monotonic=lambda: now[0])
        self.assertEqual(calls, [])
        self.assertEqual(len(connections), 1)
        self.assertFalse(connections[0].committed)
        self.assertTrue(connections[0].closed)

    def test_invalid_deadline_rejected(self):
        for value in (0, -1, float("inf"), float("nan"), True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                run_transaction(lambda: FakeConnection(), lambda _c: None,
                                timeout_seconds=value)

    def test_non_finite_or_invalid_jitter_is_rejected(self):
        for value in (float("nan"), float("inf"), -float("inf"), True, -0.001, 0.026):
            with self.subTest(value=value), self.assertRaises(ValueError):
                run_transaction(
                    lambda: FakeConnection(),
                    lambda _c: (_ for _ in ()).throw(PgError("40P01")),
                    timeout_seconds=1,
                    random_uniform=lambda _low, _high: value,
                    sleep=lambda _delay: None,
                )


if __name__ == "__main__":
    unittest.main()
