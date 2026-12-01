"""Synthetic authentication and response contracts for the metrics gateway."""
from io import BytesIO
import json
import unittest

from identity_adapter import TokenVerificationError
from postgres.metrics_gateway import PATH, application
from request_telemetry import route_template


ISSUER = "https://issuer.synthetic.invalid"
AUDIENCE = "fuelops-synthetic"


def verifier(token):
    identities = {
        "metrics-token": ("synthetic-ops", "metrics-reviewer", "supervisor"),
        "wrong-actor-token": ("synthetic-ops", "other-reviewer", "supervisor"),
        "wrong-role-token": ("synthetic-ops", "metrics-reviewer", "viewer"),
    }
    if token not in identities:
        raise TokenVerificationError()
    tenant, actor, role = identities[token]
    return {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "exp": 200,
        "sub": actor,
        "tenant": tenant,
        "role": role,
        "stations": ["synthetic-station"],
    }


def pool_snapshot():
    return {
        "max_size": 4,
        "total": 1,
        "idle": 1,
        "leased": 0,
        "creating": 0,
        "waiting": 0,
        "closed": False,
        "counters": {
            "acquisitions": 1,
            "created": 1,
            "reused": 0,
            "waits": 0,
            "acquire_timeouts": 0,
            "connect_failures": 0,
            "discarded": 0,
            "closed_idle": 0,
        },
    }


def reconciliation_snapshot():
    return {
        "threshold": 3,
        "window_seconds": 60,
        "window_active": False,
        "counts": {
            "conflict": 0,
            "non_fresh": 0,
            "not_observed": 0,
            "unavailable": 0,
        },
    }


class SnapshotProvider:
    def __init__(self, value, failure=None):
        self.value = value
        self.failure = failure
        self.calls = 0

    def metrics_snapshot(self):
        self.calls += 1
        if self.failure is not None:
            raise self.failure
        return self.value


def invoke(app, *, method="GET", path=PATH, query="", token="metrics-token",
           extra=None):
    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "CONTENT_LENGTH": "0",
        "wsgi.input": BytesIO(b""),
    }
    if token is not None:
        environ["HTTP_AUTHORIZATION"] = "Bearer " + token
    environ.update(extra or {})
    response = {}

    def start_response(status, headers):
        response["status"] = int(status.split()[0])
        response["headers"] = dict(headers)

    response["body"] = b"".join(app(environ, start_response))
    return response


class MetricsGatewayTests(unittest.TestCase):
    def make_app(self, pool_failure=None, monitor_value=None):
        self.pool = SnapshotProvider(pool_snapshot(), pool_failure)
        self.monitor = SnapshotProvider(
            reconciliation_snapshot() if monitor_value is None else monitor_value,
        )
        self.events = []
        app = application(
            self.pool, self.monitor, verifier, ISSUER, AUDIENCE,
            self.events.append,
            reader_tenant="synthetic-ops",
            reader_actor="metrics-reviewer",
            identity_clock=lambda: 100,
        )
        return app

    def test_authorized_reader_gets_bounded_prometheus_without_identity_labels(self):
        app = self.make_app()
        result = invoke(
            app, extra={
                "fuelops.principal": object(),
                "HTTP_X_ACTOR": "spoofed-reviewer",
                "HTTP_X_TENANT": "spoofed-tenant",
            },
        )
        body = result["body"].decode("utf-8")
        self.assertEqual(result["status"], 200)
        self.assertEqual(
            result["headers"]["Content-Type"],
            "text/plain; version=0.0.4; charset=utf-8",
        )
        self.assertEqual(result["headers"]["Cache-Control"], "no-store")
        self.assertEqual(result["headers"]["X-Content-Type-Options"], "nosniff")
        self.assertIn("fuelops_postgres_pool_max_size 4", body)
        self.assertIn("fuelops_reconciliation_alert_threshold 3", body)
        self.assertNotIn("synthetic-ops", body)
        self.assertNotIn("metrics-reviewer", body)
        self.assertNotIn("spoofed", body)
        self.assertNotIn("Bearer", body)
        self.assertLessEqual(len(result["body"]), 16 * 1024)
        self.assertEqual((self.pool.calls, self.monitor.calls), (1, 1))
        self.assertEqual(self.events[0]["route"], "operations.metrics")
        self.assertEqual(self.events[0]["status"], 200)
        self.assertNotIn("metrics-token", json.dumps(self.events))

    def test_missing_or_invalid_token_never_reads_snapshots(self):
        app = self.make_app()
        for token in (None, "invalid-token"):
            with self.subTest(token=token):
                result = invoke(app, token=token)
                self.assertEqual(result["status"], 401)
                self.assertEqual(json.loads(result["body"]), {
                    "error": "authentication_required",
                })
        self.assertEqual((self.pool.calls, self.monitor.calls), (0, 0))
        self.assertEqual(
            [event["route"] for event in self.events],
            ["operations.metrics", "operations.metrics"],
        )
        self.assertNotIn("invalid-token", json.dumps(self.events))

    def test_only_exact_configured_supervisor_can_read_global_metrics(self):
        app = self.make_app()
        for token in ("wrong-actor-token", "wrong-role-token"):
            with self.subTest(token=token):
                result = invoke(app, token=token)
                self.assertEqual(result["status"], 403)
                self.assertEqual(json.loads(result["body"]), {
                    "error": "metrics_forbidden",
                })
        self.assertEqual((self.pool.calls, self.monitor.calls), (0, 0))

    def test_method_path_and_query_are_bounded_before_snapshot(self):
        app = self.make_app()
        cases = (
            ("POST", PATH, "", 405),
            ("GET", PATH + "/extra", "", 404),
            ("GET", PATH, "tenant=synthetic-ops", 400),
            ("GET", PATH, "limit=1000000000", 400),
        )
        for method, path, query, expected in cases:
            with self.subTest(method=method, path=path, query=query):
                self.assertEqual(
                    invoke(app, method=method, path=path, query=query)["status"],
                    expected,
                )
        self.assertEqual((self.pool.calls, self.monitor.calls), (0, 0))

    def test_snapshot_and_formatter_failures_return_generic_unavailable(self):
        app = self.make_app(pool_failure=RuntimeError("synthetic-secret-detail"))
        result = invoke(app)
        self.assertEqual(result["status"], 503)
        self.assertEqual(json.loads(result["body"]), {
            "error": "metrics_unavailable",
        })
        self.assertNotIn("synthetic-secret-detail", result["body"].decode())
        self.assertEqual(self.monitor.calls, 0)

        invalid_pool = pool_snapshot()
        invalid_pool["tenant"] = "must-not-be-rendered"
        app = self.make_app(monitor_value=reconciliation_snapshot())
        app_pool = SnapshotProvider(invalid_pool)
        app = application(
            app_pool, self.monitor, verifier, ISSUER, AUDIENCE,
            self.events.append,
            reader_tenant="synthetic-ops",
            reader_actor="metrics-reviewer",
            identity_clock=lambda: 100,
        )
        result = invoke(app)
        self.assertEqual(result["status"], 503)
        self.assertNotIn("must-not-be-rendered", result["body"].decode())


    def test_shared_aggregation_is_rendered_without_worker_identity(self):
        events = []
        monitor = SnapshotProvider(reconciliation_snapshot())
        aggregate_calls = []
        aggregate_pool = pool_snapshot()
        aggregate_pool["max_size"] = 40

        def aggregate():
            aggregate_calls.append("read")
            return {"pool_snapshot": aggregate_pool, "worker_count": 2}

        app = application(
            None, monitor, verifier, ISSUER, AUDIENCE, events.append,
            reader_tenant="synthetic-ops",
            reader_actor="metrics-reviewer",
            aggregate_pool_metrics=aggregate,
            identity_clock=lambda: 100,
        )
        result = invoke(app)
        body = result["body"].decode("utf-8")
        self.assertEqual(result["status"], 200)
        self.assertIn("fuelops_postgres_pool_max_size 40", body)
        self.assertIn("fuelops_postgres_pool_workers 2", body)
        self.assertIn("fuelops_reconciliation_alert_threshold 3", body)
        self.assertEqual(aggregate_calls, ["read"])
        self.assertEqual(monitor.calls, 1)
        self.assertNotIn("11111111-1111-4111-8111-111111111111", body)
        self.assertNotIn("synthetic-ops", body)
        self.assertEqual(events[0]["route"], "operations.metrics")

    def test_authentication_and_exact_reader_authorization_precede_aggregation(self):
        events = []
        monitor = SnapshotProvider(reconciliation_snapshot())
        aggregate_calls = []

        def aggregate():
            aggregate_calls.append("read")
            return {"pool_snapshot": pool_snapshot(), "worker_count": 1}

        app = application(
            None, monitor, verifier, ISSUER, AUDIENCE, events.append,
            reader_tenant="synthetic-ops",
            reader_actor="metrics-reviewer",
            aggregate_pool_metrics=aggregate,
            identity_clock=lambda: 100,
        )
        for token, expected in (
            (None, 401),
            ("wrong-actor-token", 403),
            ("wrong-role-token", 403),
        ):
            with self.subTest(token=token):
                self.assertEqual(invoke(app, token=token)["status"], expected)
        self.assertEqual(aggregate_calls, [])
        self.assertEqual(monitor.calls, 0)

    def test_shared_aggregation_errors_and_invalid_shapes_fail_closed(self):
        events = []
        monitor = SnapshotProvider(reconciliation_snapshot())

        def broken_aggregate():
            raise RuntimeError("synthetic-database-detail")

        app = application(
            None, monitor, verifier, ISSUER, AUDIENCE, events.append,
            reader_tenant="synthetic-ops",
            reader_actor="metrics-reviewer",
            aggregate_pool_metrics=broken_aggregate,
            identity_clock=lambda: 100,
        )
        result = invoke(app)
        self.assertEqual(result["status"], 503)
        self.assertEqual(json.loads(result["body"]), {"error": "metrics_unavailable"})
        self.assertNotIn("synthetic-database-detail", result["body"].decode())
        self.assertEqual(monitor.calls, 0)

        invalid = application(
            None, monitor, verifier, ISSUER, AUDIENCE, events.append,
            reader_tenant="synthetic-ops",
            reader_actor="metrics-reviewer",
            aggregate_pool_metrics=lambda: {
                "pool_snapshot": pool_snapshot(), "worker_count": 129,
            },
            identity_clock=lambda: 100,
        )
        self.assertEqual(invoke(invalid)["status"], 503)
        self.assertEqual(monitor.calls, 0)

    def test_metrics_route_has_one_fixed_telemetry_label(self):
        self.assertEqual(route_template(PATH), "operations.metrics")
        self.assertEqual(route_template(PATH + "/secret"), "unmatched")

    def test_configuration_requires_explicit_reader_and_snapshot_providers(self):
        pool = SnapshotProvider(pool_snapshot())
        monitor = SnapshotProvider(reconciliation_snapshot())
        for tenant, actor in (("", "reviewer"), ("synthetic-ops", "bad actor")):
            with self.subTest(tenant=tenant, actor=actor):
                with self.assertRaises(ValueError):
                    application(
                        pool, monitor, verifier, ISSUER, AUDIENCE,
                        lambda event: None,
                        reader_tenant=tenant, reader_actor=actor,
                    )
        with self.assertRaises(ValueError):
            application(
                object(), monitor, verifier, ISSUER, AUDIENCE,
                lambda event: None,
                reader_tenant="synthetic-ops", reader_actor="metrics-reviewer",
            )
        with self.assertRaises(ValueError):
            application(
                None, monitor, verifier, ISSUER, AUDIENCE,
                lambda event: None,
                reader_tenant="synthetic-ops", reader_actor="metrics-reviewer",
            )
        with self.assertRaises(ValueError):
            application(
                None, monitor, verifier, ISSUER, AUDIENCE,
                lambda event: None,
                reader_tenant="synthetic-ops", reader_actor="metrics-reviewer",
                aggregate_pool_metrics=object(),
            )


if __name__ == "__main__":
    unittest.main()
