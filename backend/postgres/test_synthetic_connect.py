"""Driver-independent contracts for the loopback synthetic connect factory."""
import unittest

from postgres.connection_pool import SyntheticConnectionPool
from postgres.request_deadline import RequestDeadline
from postgres.synthetic_connect import SyntheticPostgresConnect
from postgres.test_connection_pool import FakeConnection
from stock_api import ApiError

DSN = "postgresql://fuelops_test:synthetic-password@127.0.0.1:5432/fuelops_test"
SCHEMA = "fuelops_pool_synthetic"


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class SyntheticConnectTests(unittest.TestCase):
    def test_configuration_rejects_remote_or_request_selectable_targets(self):
        bad_dsns = (
            "postgresql://fuelops_test:synthetic-password@remote.invalid/fuelops_test",
            "postgresql://fuelops_test:synthetic-password@127.0.0.1/production",
            "postgresql://other:synthetic-password@127.0.0.1/fuelops_test",
            DSN + "?connect_timeout=30", DSN + "#fragment",
            "postgresql://fuelops_test@127.0.0.1/fuelops_test",
        )
        for dsn in bad_dsns:
            with self.subTest(dsn=dsn), self.assertRaises(ValueError) as caught:
                SyntheticPostgresConnect(dsn, SCHEMA)
            self.assertNotIn("synthetic-password", str(caught.exception))
        for schema in ("public", "fuelops_x; DROP SCHEMA public", "fuelops_" + "a" * 56):
            with self.subTest(schema=schema), self.assertRaises(ValueError):
                SyntheticPostgresConnect(DSN, schema)
        for timeout in (0, 1, 31, True, 2.5):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                SyntheticPostgresConnect(DSN, SCHEMA, connect_timeout=timeout)

    def test_fixed_options_and_remaining_budget_are_passed_to_connector(self):
        calls = []
        def connect(dsn, **kwargs):
            calls.append((dsn, kwargs))
            return FakeConnection()
        clock = Clock()
        deadline = RequestDeadline(5, clock=clock)
        clock.now = 2.1
        factory = SyntheticPostgresConnect(
            DSN, SCHEMA, connect_timeout=10, connector=connect,
        )
        connection = factory(deadline=deadline)
        self.assertFalse(connection.closed)
        self.assertEqual(calls, [(DSN, {
            "connect_timeout": 2, "options": "-c search_path=" + SCHEMA,
        })])
        factory()
        self.assertEqual(calls[-1][1]["connect_timeout"], 10)

    def test_sub_two_second_budget_rejects_before_connect_and_releases_capacity(self):
        calls = []
        def connect(*args, **kwargs):
            calls.append((args, kwargs))
            return FakeConnection()
        factory = SyntheticPostgresConnect(DSN, SCHEMA, connector=connect)
        pool = SyntheticConnectionPool(factory, max_size=1)
        try:
            with self.assertRaises(ApiError) as caught:
                with pool.lease(deadline=RequestDeadline(1.9)):
                    self.fail("short budget opened a connection")
            self.assertEqual((caught.exception.status, caught.exception.code),
                             (503, "request_deadline_exceeded"))
            self.assertEqual(calls, [])
            with pool.lease() as connection:
                self.assertFalse(connection.closed)
            self.assertEqual(len(calls), 1)
        finally:
            pool.close()

    def test_late_connection_is_discarded_and_driver_errors_are_secret_safe(self):
        clock = Clock()
        created = []
        def late(*_args, **_kwargs):
            clock.now = 3
            connection = FakeConnection()
            created.append(connection)
            return connection
        pool = SyntheticConnectionPool(
            SyntheticPostgresConnect(DSN, SCHEMA, connector=late), max_size=1,
        )
        try:
            with self.assertRaises(ApiError) as caught:
                with pool.lease(deadline=RequestDeadline(2, clock=clock)):
                    self.fail("late connection was leased")
            self.assertEqual(caught.exception.code, "request_deadline_exceeded")
            self.assertTrue(created[0].closed)
        finally:
            pool.close()

        def fail(*_args, **_kwargs):
            raise RuntimeError("synthetic-password driver detail")
        pool = SyntheticConnectionPool(
            SyntheticPostgresConnect(DSN, SCHEMA, connector=fail), max_size=1,
        )
        try:
            with self.assertRaises(ApiError) as caught:
                with pool.lease():
                    self.fail("failed connection was leased")
            self.assertEqual(caught.exception.code, "connection_unavailable")
            self.assertNotIn("synthetic-password", str(caught.exception))
        finally:
            pool.close()


if __name__ == "__main__":
    unittest.main()
