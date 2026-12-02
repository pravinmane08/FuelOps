"""Driver-independent synthetic connection lease and gateway contracts."""
from io import BytesIO
import json
import threading
import time
import unittest
from types import SimpleNamespace

from identity_adapter import TokenVerificationError
from postgres.connection_pool import SyntheticConnectionPool
from postgres.correction_gateway import application
from stock_api import ApiError


class FakeConnection:
    def __init__(self, state="IDLE"):
        self.closed = False
        self.broken = False
        self.info = SimpleNamespace(
            transaction_status=SimpleNamespace(name=state),
        )

    def close(self):
        self.closed = True


class Factory:
    def __init__(self):
        self.created = []

    def __call__(self, *, deadline=None):
        connection = FakeConnection()
        self.created.append(connection)
        return connection


class PoolTests(unittest.TestCase):
    def test_configuration_is_bounded(self):
        for kwargs in ({"max_size": 0}, {"max_size": True}, {"max_size": 33},
                       {"acquire_timeout": 0}, {"acquire_timeout": float("nan")},
                       {"acquire_timeout": 31}, {"acquire_timeout": True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                SyntheticConnectionPool(Factory(), **kwargs)
        with self.assertRaises(ValueError):
            SyntheticConnectionPool(None)

    def test_exclusive_reuse_and_close(self):
        factory = Factory()
        pool = SyntheticConnectionPool(factory, max_size=1)
        with pool.lease() as first:
            self.assertFalse(first.closed)
        with pool.lease() as second:
            self.assertIs(first, second)
        self.assertEqual(len(factory.created), 1)
        pool.close()
        self.assertTrue(first.closed)
        pool.close()
        with self.assertRaises(ApiError) as caught:
            with pool.lease():
                self.fail("closed pool leased a connection")
        self.assertEqual((caught.exception.status, caught.exception.code),
                         (503, "connection_pool_closed"))

    def test_capacity_timeout_and_waiter_wakeup(self):
        factory = Factory()
        pool = SyntheticConnectionPool(factory, max_size=1, acquire_timeout=0.2)
        with pool.lease() as held:
            started = time.monotonic()
            with self.assertRaises(ApiError) as caught:
                with pool.lease():
                    self.fail("saturated pool leased a connection")
            self.assertEqual(caught.exception.code, "connection_pool_exhausted")
            self.assertGreaterEqual(time.monotonic() - started, 0.1)
            self.assertEqual(len(factory.created), 1)
            acquired = threading.Event()
            result = []
            def wait():
                try:
                    with pool.lease() as connection:
                        result.append(connection)
                        acquired.set()
                except Exception as exc:
                    result.append(exc)
            thread = threading.Thread(target=wait)
            thread.start()
            self.assertFalse(acquired.wait(0.02))
        self.assertTrue(acquired.wait(1))
        thread.join(1)
        self.assertEqual(result, [held])
        pool.close()

    def test_exception_non_idle_and_broken_connections_are_discarded(self):
        factory = Factory()
        pool = SyntheticConnectionPool(factory, max_size=1)
        with self.assertRaisesRegex(RuntimeError, "synthetic failure"):
            with pool.lease() as first:
                raise RuntimeError("synthetic failure")
        self.assertTrue(first.closed)
        with pool.lease() as second:
            second.info.transaction_status.name = "INTRANS"
        self.assertTrue(second.closed)
        with pool.lease() as third:
            third.broken = True
        self.assertTrue(third.closed)
        with pool.lease() as fourth:
            self.assertIsNot(fourth, third)
            pool.close()
        self.assertTrue(fourth.closed)

    def test_factory_failure_and_unusable_connection_do_not_leak_capacity(self):
        calls = []
        factory = Factory()
        def connect(*, deadline=None):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("secret-driver-detail")
            if len(calls) == 2:
                connection = factory()
                connection.info.transaction_status.name = "INTRANS"
                return connection
            return factory()
        pool = SyntheticConnectionPool(connect, max_size=1)
        for _ in range(2):
            with self.assertRaises(ApiError) as caught:
                with pool.lease():
                    self.fail("unavailable connection was leased")
            self.assertEqual(caught.exception.code, "connection_unavailable")
            self.assertNotIn("secret", str(caught.exception))
        self.assertTrue(factory.created[0].closed)
        with pool.lease() as connection:
            self.assertFalse(connection.closed)
        pool.close()

    def test_close_wakes_waiter_and_drains_active_lease(self):
        pool = SyntheticConnectionPool(Factory(), max_size=1, acquire_timeout=1)
        result = []
        with pool.lease() as held:
            def wait():
                try:
                    with pool.lease():
                        result.append("unexpected")
                except ApiError as exc:
                    result.append(exc.code)
            thread = threading.Thread(target=wait)
            thread.start()
            pool.close()
            thread.join(1)
            self.assertFalse(thread.is_alive())
            self.assertEqual(result, ["connection_pool_closed"])
            self.assertFalse(held.closed)
        self.assertTrue(held.closed)

    def test_metrics_snapshot_tracks_creation_reuse_release_and_close(self):
        factory = Factory()
        pool = SyntheticConnectionPool(factory, max_size=1)
        initial = pool.metrics_snapshot()
        self.assertEqual((initial["total"], initial["idle"], initial["leased"],
                          initial["creating"], initial["waiting"]),
                         (0, 0, 0, 0, 0))
        self.assertEqual(initial["counters"]["acquisitions"], 0)

        with pool.lease() as first:
            active = pool.metrics_snapshot()
            self.assertEqual((active["total"], active["leased"], active["idle"]),
                             (1, 1, 0))
            self.assertEqual(active["counters"]["created"], 1)
        idle = pool.metrics_snapshot()
        self.assertEqual((idle["total"], idle["leased"], idle["idle"]), (1, 0, 1))
        self.assertEqual(idle["counters"]["acquisitions"], 1)

        with pool.lease() as second:
            self.assertIs(first, second)
        reused = pool.metrics_snapshot()
        self.assertEqual(reused["counters"]["reused"], 1)
        self.assertEqual(reused["counters"]["acquisitions"], 2)

        # Mutating a returned snapshot cannot mutate the pool's counters.
        reused["counters"]["created"] = 999
        self.assertEqual(pool.metrics_snapshot()["counters"]["created"], 1)

        pool.close()
        closed = pool.metrics_snapshot()
        self.assertTrue(closed["closed"])
        self.assertEqual((closed["total"], closed["idle"], closed["leased"]), (0, 0, 0))
        self.assertEqual(closed["counters"]["closed_idle"], 1)
        self.assertEqual(set(closed), {
            "max_size", "total", "idle", "leased", "creating", "waiting", "closed", "counters",
        })
        self.assertNotIn("connection", json.dumps(closed).lower())
        self.assertNotIn("dsn", json.dumps(closed).lower())

    def test_metrics_count_capacity_timeouts_and_unhealthy_discards(self):
        factory = Factory()
        pool = SyntheticConnectionPool(factory, max_size=1, acquire_timeout=0.01)
        with pool.lease():
            with self.assertRaises(ApiError) as caught:
                with pool.lease():
                    self.fail("saturated pool leased a connection")
            self.assertEqual(caught.exception.code, "connection_pool_exhausted")
        snapshot = pool.metrics_snapshot()
        self.assertEqual(snapshot["counters"]["acquire_timeouts"], 1)
        self.assertEqual(snapshot["counters"]["waits"], 1)

        with pool.lease() as connection:
            connection.broken = True
        snapshot = pool.metrics_snapshot()
        self.assertEqual(snapshot["counters"]["discarded"], 1)
        self.assertEqual(snapshot["total"], 0)
        pool.close()

    def test_gateway_rejects_before_lease_and_reports_saturation_without_details(self):
        factory = Factory()
        pool = SyntheticConnectionPool(factory, max_size=1, acquire_timeout=0.02)
        events = []
        def verifier(token):
            if token != "synthetic-token":
                raise TokenVerificationError()
            return {"iss": "synthetic-issuer", "aud": "synthetic-audience", "exp": 2000,
                    "sub": "viewer", "tenant": "tenant-a", "role": "viewer",
                    "stations": ["station-1"]}
        app = application(pool.lease, verifier, "synthetic-issuer", "synthetic-audience",
                          events.append, identity_clock=lambda: 1000)
        def request(token):
            env = {"REQUEST_METHOD": "GET",
                   "PATH_INFO": "/v1/stations/station-1/shifts/shift-1/correction",
                   "HTTP_AUTHORIZATION": "Bearer " + token, "wsgi.input": BytesIO()}
            response = []
            body = b"".join(app(env, lambda status, headers: response.append(status)))
            return response[0], json.loads(body)
        with pool.lease():
            self.assertEqual(request("bad-token")[0], "401 Unauthorized")
            self.assertEqual(request("synthetic-token"),
                             ("503 Service Unavailable", {"error": "connection_pool_exhausted"}))
        self.assertEqual(len(factory.created), 1)
        self.assertEqual([event["status"] for event in events], [401, 503])
        self.assertNotIn("synthetic-token", json.dumps(events))
        pool.close()


if __name__ == "__main__":
    unittest.main()
