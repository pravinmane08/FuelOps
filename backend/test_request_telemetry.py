"""Synthetic secret-safe request telemetry contracts."""
from io import BytesIO
import json
import re
import sqlite3
import unittest

from identity_adapter import VerifiedIdentityMiddleware
from request_telemetry import RequestTelemetry, route_template
from stock_api import StockStore, application


class RequestTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.events = []
        claims = {
            "iss": "https://issuer.synthetic.invalid", "aud": "fuelops-synthetic",
            "exp": 2000, "sub": "operator-secret", "tenant": "tenant-secret",
            "role": "operator", "stations": ["station-secret"],
        }

        def verify(token):
            from identity_adapter import TokenVerificationError
            if token != "synthetic-secret-token":
                raise TokenVerificationError()
            return claims

        identity = VerifiedIdentityMiddleware(
            application(StockStore(self.db)), verify,
            claims["iss"], claims["aud"], clock=lambda: 1000,
        )
        self.app = RequestTelemetry(identity, self.events.append)

    def request(self, method="GET",
                path="/v1/stations/station-secret/stock/product-secret",
                token="synthetic-secret-token", payload=None, key=None, app=None):
        raw = json.dumps(payload).encode() if payload is not None else b""
        env = {
            "REQUEST_METHOD": method, "PATH_INFO": path,
            "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(raw)),
            "wsgi.input": BytesIO(raw),
            "HTTP_AUTHORIZATION": "Bearer " + token,
            "HTTP_X_FUELOPS_REQUEST_ID": "client-supplied-secret",
        }
        if key is not None:
            env["HTTP_IDEMPOTENCY_KEY"] = key
        response = []
        body = b"".join((app or self.app)(
            env, lambda status, headers: response.append((status, headers)),
        ))
        return response[0], json.loads(body)

    def test_statuses_routes_and_no_caller_data(self):
        payload = {
            "product": "product-secret", "kind": "RECEIPT",
            "quantity_litres": "10.000", "reference": "reference-secret",
        }
        path = "/v1/stations/station-secret/movements"
        first, _ = self.request("POST", path, payload=payload, key="key-secret")
        replay, _ = self.request("POST", path, payload=payload, key="key-secret")
        conflict, _ = self.request(
            "POST", path, payload=dict(payload, quantity_litres="11.000"),
            key="key-secret",
        )
        forbidden, _ = self.request(path="/v1/stations/other-secret/stock/product-secret")
        unauthorized, _ = self.request(token="invalid-secret-token")
        unmatched, _ = self.request(path="/secret-path-value")
        self.assertEqual(
            [item[0] for item in (first, replay, conflict, forbidden, unauthorized, unmatched)],
            ["201 Created", "200 OK", "409 Conflict", "403 Forbidden",
             "401 Unauthorized", "404 Not Found"],
        )
        self.assertEqual([e["route"] for e in self.events],
                         ["stock.movement"] * 3 + ["stock.balance", "stock.balance", "unmatched"])
        self.assertEqual([e["status"] for e in self.events], [201, 200, 409, 403, 401, 404])
        self.assertEqual([e["outcome"] for e in self.events],
                         ["ok", "ok", "rejected", "rejected", "rejected", "rejected"])
        encoded = json.dumps(self.events)
        for secret in ("secret", "Bearer", "Authorization", "product", "reference"):
            self.assertNotIn(secret, encoded)
        ids = [e["request_id"] for e in self.events]
        self.assertEqual(len(set(ids)), len(ids))
        for (status, headers), event in zip(
                (first, replay, conflict, forbidden, unauthorized, unmatched), self.events):
            self.assertRegex(event["request_id"], r"^[0-9a-f]{32}$")
            self.assertEqual(dict(headers)["X-FuelOps-Request-ID"], event["request_id"])
            self.assertGreaterEqual(event["duration_ms"], 0)
            self.assertEqual(set(event), {
                "event", "request_id", "method", "route", "status", "outcome", "duration_ms",
            })

    def test_route_templates_are_bounded_and_do_not_echo_segments(self):
        routes = {
            "/v1/stations/private/movements": "stock.movement",
            "/v1/stations/private/stock/private": "stock.balance",
            "/v1/stations/private/shifts/open": "shift.open",
            "/v1/stations/private/shifts/close": "shift.close",
            "/v1/stations/private/shifts/approve": "shift.approve",
            "/v1/stations/private/shifts/private": "shift.read",
            "/v1/stations/private/shifts/private/lifecycle": "shift.lifecycle",
            "/private": "unmatched",
            "/v1/stations/private/stock/" + "x" * 2000: "unmatched",
            "/v1/reconciliation/alerts/dead-letters": "reconciliation.alert_dead_letter",
            "/v1/reconciliation/alerts/dead-letters/requeue": "reconciliation.alert_dead_letter",
            "/v1/reconciliation/alerts/dead-letters/history": "reconciliation.alert_dead_letter",
        }
        for path, expected in routes.items():
            with self.subTest(expected=expected):
                self.assertEqual(route_template(path), expected)
        self.assertEqual(route_template(None), "unmatched")

    def test_exception_and_stream_failure_are_observed_once_without_details(self):
        def broken(environ, start_response):
            raise RuntimeError("exception-secret")

        app = RequestTelemetry(broken, self.events.append)
        with self.assertRaisesRegex(RuntimeError, "exception-secret"):
            app({}, lambda status, headers: None)
        self.assertEqual((self.events[-1]["status"], self.events[-1]["outcome"]), (500, "error"))

        def streaming(environ, start_response):
            start_response("200 OK", [])
            def body():
                yield b"partial"
                raise RuntimeError("stream-secret")
            return body()

        app = RequestTelemetry(streaming, self.events.append)
        iterable = app({}, lambda status, headers: None)
        iterator = iter(iterable)
        self.assertEqual(next(iterator), b"partial")
        with self.assertRaisesRegex(RuntimeError, "stream-secret"):
            next(iterator)
        iterable.close()
        self.assertEqual(len(self.events), 2)
        self.assertEqual((self.events[-1]["status"], self.events[-1]["outcome"]), (200, "error"))
        self.assertNotIn("secret", json.dumps(self.events))

    def test_close_without_iteration_and_sink_failure(self):
        class Body:
            closed = False
            def __iter__(self):
                return iter([b"unused"])
            def close(self):
                self.closed = True

        body = Body()
        def app(environ, start_response):
            start_response("200 OK", [])
            return body

        iterable = RequestTelemetry(app, self.events.append)({}, lambda status, headers: None)
        iterable.close()
        iterable.close()
        self.assertTrue(body.closed)
        self.assertEqual(len(self.events), 1)

        def failing_sink(event):
            raise RuntimeError("sink-secret")

        response, body = self.request(app=RequestTelemetry(
            application(StockStore(self.db)), failing_sink,
        ))
        # No principal was injected, so the original API's 401 is preserved.
        self.assertEqual((response[0], body), ("401 Unauthorized", {"error": "authentication_required"}))

    def test_internal_request_id_overwrites_spoofed_environ_value(self):
        seen = []
        def app(environ, start_response):
            seen.append(environ["fuelops.request_id"])
            start_response("200 OK", [])
            return [b"{}"]

        environ = {"fuelops.request_id": "caller-secret"}
        response = []
        body = b"".join(RequestTelemetry(app, self.events.append)(
            environ, lambda status, headers: response.append((status, headers)),
        ))
        self.assertEqual(body, b"{}")
        self.assertRegex(seen[0], r"^[0-9a-f]{32}$")
        self.assertEqual(seen[0], self.events[0]["request_id"])
        self.assertEqual(dict(response[0][1])["X-FuelOps-Request-ID"], seen[0])
        self.assertNotIn("caller-secret", json.dumps(self.events))

    def test_configuration_and_clock_failure(self):
        with self.assertRaises(ValueError):
            RequestTelemetry(None, self.events.append)
        with self.assertRaises(ValueError):
            RequestTelemetry(self.app, None)
        app = RequestTelemetry(self.app, self.events.append, clock=lambda: float("nan"))
        response, _ = self.request(app=app)
        self.assertEqual(response[0], "200 OK")
        # Inner and outer adapters each emit; invalid clocks fail safely.
        self.assertEqual(self.events[-1]["duration_ms"], 0.0)


if __name__ == "__main__":
    unittest.main()
