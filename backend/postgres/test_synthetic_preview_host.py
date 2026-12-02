"""Loopback-only synthetic preview host contracts; never use live data.

The HTTP server binds only to 127.0.0.1 on an ephemeral port. The session
resolver and verifier use deterministic synthetic values, not credentials.
"""
from contextlib import contextmanager
import json
from pathlib import Path
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from wsgiref.simple_server import WSGIRequestHandler, make_server

from identity_adapter import TokenVerificationError, VerifiedIdentityMiddleware
from postgres import synthetic_preview_host
from postgres.correction_gateway import application as correction_gateway
from stock_api import ApiError, authorize, json_response
from postgres.test_postgres_correction_api import DSN, ENABLED
from postgres.test_postgres_ledger import OPEN, CLOSE
from postgres.test_postgres_correction import CORRECT
from postgres.migrate import apply_migrations

try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None

ISSUER = "https://issuer.synthetic.invalid"
AUDIENCE = "fuelops-synthetic"
WEB = Path(__file__).resolve().parents[2] / "web"
SESSIONS = {
    "viewer-session": "synthetic-viewer-token",
    "other-session": "synthetic-other-token",
    "supervisor-session": "synthetic-supervisor-token",
}


def resolve_session(session_id):
    return SESSIONS.get(session_id)


def verifier(token):
    identities = {
        "synthetic-viewer-token": ("tenant-a", "viewer-a", "viewer", ["station-1"]),
        "synthetic-other-token": ("tenant-b", "viewer-b", "viewer", ["station-1"]),
        "synthetic-supervisor-token": ("tenant-a", "supervisor", "supervisor", ["station-1"]),
    }
    if token not in identities:
        raise TokenVerificationError()
    tenant, actor, role, stations = identities[token]
    return {"iss": ISSUER, "aud": AUDIENCE, "exp": time.time() + 300,
            "sub": actor, "tenant": tenant, "role": role, "stations": stations}


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *_args):
        pass


@contextmanager
def loopback(app):
    server = make_server("127.0.0.1", 0, app, handler_class=QuietHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield "http://127.0.0.1:" + str(server.server_port)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def request(origin, path, *, method="GET", cookie=None, authorization=None, key=None):
    headers = {}
    if cookie is not None:
        headers["Cookie"] = cookie
    if authorization is not None:
        headers["Authorization"] = authorization
    if key is not None:
        headers["Idempotency-Key"] = key
    req = Request(origin + path, method=method, headers=headers,
                  data=b"{}" if method == "POST" else None)
    try:
        response = urlopen(req, timeout=5)
    except HTTPError as exc:
        response = exc
    with response:
        return response.status, response.headers, response.read()


def json_body(result):
    return json.loads(result[2])


class PreviewHostTests(unittest.TestCase):
    def test_static_allowlist_headers_and_read_only_surface(self):
        def unused(_environ, _start_response):
            self.fail("static or rejected routes must not reach the gateway")

        app = synthetic_preview_host.application(unused, WEB, resolve_session)
        with loopback(app) as origin:
            for path, content_type in [
                ("/correction-preview.html", "text/html"),
                ("/correction-preview.mjs", "text/javascript"),
                ("/correction-read-client.mjs", "text/javascript"),
                ("/dashboard.css", "text/css"),
            ]:
                status, headers, body = request(origin, path)
                self.assertEqual(status, 200)
                self.assertTrue(headers["Content-Type"].startswith(content_type))
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
                self.assertGreater(len(body), 0)
            for path in ("/", "/backend/identity_adapter.py", "/../README.md",
                         "/correction-preview.html/extra"):
                self.assertEqual(request(origin, path)[0], 404)
            self.assertEqual(request(origin, "/correction-preview.html", method="POST")[0], 405)
            self.assertEqual(request(origin, "/v1/stations/station-1/shifts/correct",
                                     method="POST")[0], 405)

    def test_only_resolved_session_reaches_verified_identity(self):
        seen = []

        def endpoint(environ, start_response):
            principal = environ["fuelops.principal"]
            seen.append((principal, environ.get("HTTP_COOKIE"),
                         environ.get("HTTP_AUTHORIZATION")))
            try:
                authorize(principal, "station-1", "stock:read")
            except ApiError as exc:
                return json_response(start_response, "403 Forbidden", {"error": exc.code})
            return json_response(start_response, "200 OK", {"tenant": principal.tenant})

        identity = VerifiedIdentityMiddleware(endpoint, verifier, ISSUER, AUDIENCE)
        app = synthetic_preview_host.application(identity, WEB, resolve_session)
        path = "/v1/stations/station-1/shifts/shift-1/correction"
        with loopback(app) as origin:
            # A caller-provided Bearer token cannot bypass the session boundary.
            for cookie in (None, "fuelops_preview_session=unknown",
                           "fuelops_preview_session=viewer-session; fuelops_preview_session=other-session",
                           "fuelops_preview_session=bad%20id"):
                result = request(origin, path, cookie=cookie,
                                 authorization="Bearer synthetic-viewer-token")
                self.assertEqual(result[0], 401)
                self.assertEqual(json_body(result)["error"], "authentication_required")
            result = request(origin, path, cookie="fuelops_preview_session=viewer-session",
                             authorization="Bearer attacker-controlled")
            self.assertEqual(result[0], 200)
            self.assertEqual(json_body(result), {"tenant": "tenant-a"})
            self.assertEqual(result[1]["Cache-Control"], "no-store")
            self.assertEqual(len(seen), 1)
            self.assertIsNone(seen[0][1])  # cookie is not forwarded to the API
            self.assertEqual(seen[0][2], "Bearer synthetic-viewer-token")
            self.assertNotIn(b"synthetic-viewer-token", result[2])


@unittest.skipUnless(ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database")
class PostgresPreviewHostTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_preview_" + __import__("uuid").uuid4().hex
        self.admin = psycopg.connect(DSN, autocommit=True)
        self.admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.db = self.connect()
        apply_migrations(self.db, expected_schema=self.schema)
        self.leases = []

    def tearDown(self):
        self.db.close()
        self.admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema)))
        self.admin.close()

    def connect(self):
        conn = psycopg.connect(DSN)
        conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema)))
        conn.commit()
        return conn

    def test_real_http_static_session_and_postgres_correction_read(self):
        self.db.execute(OPEN, ("tenant-a", "station-1", "shift-1", "diesel",
                                100000, "operator", "open-1"))
        self.db.execute(CLOSE, ("tenant-a", "station-1", "shift-1", "diesel",
                                 100000, 110000, 6000, 59000, "operator", "close-1"))
        self.db.execute(CORRECT, ("tenant-a", "station-1", "shift-1", 59000, 60000,
                                   "cash_count_error", "supervisor", "fix-1"))
        self.db.commit()

        @contextmanager
        def scope(*, deadline=None):
            conn = self.connect()
            self.leases.append("acquired")
            try:
                yield conn
            finally:
                conn.close()
                self.leases.append("released")

        events = []
        gateway = correction_gateway(scope, verifier, ISSUER, AUDIENCE, events.append)
        app = synthetic_preview_host.application(gateway, WEB, resolve_session)
        cookie = "fuelops_preview_session=viewer-session"
        path = "/v1/stations/station-1/shifts/shift-1/correction"
        with loopback(app) as origin:
            self.assertEqual(request(origin, "/correction-preview.html")[0], 200)
            self.assertEqual(request(origin, path)[0], 401)
            self.assertEqual(self.leases, [])
            result = request(origin, path, cookie=cookie)
            self.assertEqual(result[0], 200)
            fact = json_body(result)
            self.assertEqual((fact["tenant"], fact["station"], fact["shift_id"],
                              fact["original_collected_rupees"],
                              fact["corrected_collected_rupees"], fact["delta_rupees"]),
                             ("tenant-a", "station-1", "shift-1", "590.00", "600.00", "10.00"))
            self.assertNotIn("idempotency_key", fact)
            self.assertEqual(result[1]["Cache-Control"], "no-store")
            outcome = path + "/outcome"
            self.assertEqual(request(origin, outcome, cookie=cookie, key="fix-1")[0], 403)
            supervisor = "fuelops_preview_session=supervisor-session"
            observed = request(origin, outcome, cookie=supervisor, key="fix-1")
            self.assertEqual(observed[0], 200)
            self.assertEqual(json_body(observed), fact)
            self.assertEqual(json_body(request(origin, outcome, cookie=supervisor,
                                               key="missing-key"))["error"],
                             "correction_outcome_not_found")
            self.assertEqual(json_body(request(origin, outcome, cookie=supervisor,
                                               key=None))["error"],
                             "invalid_idempotency_key")
            self.assertEqual(request(origin, path,
                                     cookie="fuelops_preview_session=other-session")[0], 404)
            self.assertEqual(json_body(request(origin,
                "/v1/stations/station-1/shifts/missing/correction", cookie=cookie))["error"],
                "correction_not_found")
            self.assertEqual(request(origin, "/v1/stations/station-1/shifts/correct",
                                     method="POST", cookie=cookie)[0], 405)
        self.assertEqual(self.leases, ["acquired", "released"] * 6)
        self.assertEqual([event["route"] for event in events],
                         ["shift.correction", "shift.correction",  # unauthenticated read
                          "shift.correction_outcome", "shift.correction_outcome",
                          "shift.correction_outcome", "shift.correction_outcome",
                          "shift.correction", "shift.correction"])
        self.assertNotIn("synthetic-viewer-token", json.dumps(events))
        self.assertNotIn("fix-1", json.dumps(events))
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_shift_cash_correction").fetchone()[0], 1)
        self.db.commit()


if __name__ == "__main__":
    unittest.main()
