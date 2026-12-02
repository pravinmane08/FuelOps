"""Same-origin authenticated dashboard preview contracts using synthetic data only."""
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import unittest

from dashboard_read_api import application as dashboard_application
from identity_adapter import TokenVerificationError, VerifiedIdentityMiddleware
from postgres.dashboard_preview_host import application as preview_application
from request_telemetry import RequestTelemetry
from stock_api import Principal, StockStore

ISSUER = "https://issuer.synthetic.invalid"
AUDIENCE = "fuelops-synthetic"
WEB = Path(__file__).resolve().parents[2] / "web"
SESSIONS = {
    "viewer-session": "synthetic-viewer-token",
    "other-tenant-session": "synthetic-other-tenant-token",
    "other-station-session": "synthetic-other-station-token",
}


def resolve_session(session_id):
    return SESSIONS.get(session_id)


def verifier(token):
    claims = {
        "synthetic-viewer-token": ("tenant-a", "viewer-a", "viewer", ["station-1"]),
        "synthetic-other-tenant-token": ("tenant-b", "viewer-b", "viewer", ["station-1"]),
        "synthetic-other-station-token": ("tenant-a", "viewer-other", "viewer", ["station-2"]),
    }
    if token not in claims:
        raise TokenVerificationError()
    tenant, actor, role, stations = claims[token]
    return {
        "iss": ISSUER, "aud": AUDIENCE, "exp": 2000,
        "sub": actor, "tenant": tenant, "role": role, "stations": stations,
    }


class DashboardPreviewHostTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        store = StockStore(self.db)
        self.events = []
        identity = VerifiedIdentityMiddleware(
            dashboard_application(store), verifier, ISSUER, AUDIENCE,
            clock=lambda: 1000,
        )
        api = RequestTelemetry(identity, emit=self.events.append)
        self.app = preview_application(api, WEB, resolve_session)
        self.db.execute(
            """INSERT INTO stock_movement
               (id, tenant, station, product, kind, quantity_milli,
                reference, idempotency_key, actor)
               VALUES (1, 'tenant-a', 'station-1', 'diesel', 'RECEIPT',
                       1000, 'synthetic-delivery', 'synthetic-receipt', 'operator-a')"""
        )

    def request(self, path, *, method="GET", cookie=None, authorization=None,
                query="", principal=None):
        environ = {
            "REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": query,
            "CONTENT_LENGTH": "0", "wsgi.input": BytesIO(b""),
        }
        if cookie is not None:
            environ["HTTP_COOKIE"] = cookie
        if authorization is not None:
            environ["HTTP_AUTHORIZATION"] = authorization
        if principal is not None:
            environ["fuelops.principal"] = principal
        response = []
        body = b"".join(self.app(
            environ, lambda status, headers: response.append((status, headers)),
        ))
        return response[0][0], dict(response[0][1]), body

    def test_static_allowlist_and_security_headers(self):
        for path, content_type in (
            ("/", "text/html"),
            ("/dashboard-api-preview.html", "text/html"),
            ("/dashboard-api-preview.mjs", "text/javascript"),
            ("/dashboard-read-client.mjs", "text/javascript"),
            ("/dashboard.css", "text/css"),
        ):
            status, headers, body = self.request(path)
            self.assertEqual(status, "200 OK")
            self.assertTrue(headers["Content-Type"].startswith(content_type))
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
            self.assertTrue(body)
        for path in ("/backend/identity_adapter.py", "/../README.md", "/unknown"):
            self.assertEqual(self.request(path)[0], "404 Not Found")
        self.assertEqual(self.request("/dashboard-api-preview.html", method="POST")[0],
                         "405 Method Not Allowed")

    def test_only_resolved_session_reaches_verified_dashboard_reads(self):
        forged = Principal("tenant-b", "forged", "supervisor", frozenset(("station-2",)))
        # Caller-provided Bearer and principal values cannot bypass the session resolver.
        status, _, body = self.request(
            "/v1/stations/station-1/stock/diesel",
            authorization="Bearer synthetic-viewer-token", principal=forged,
        )
        self.assertEqual(status, "401 Unauthorized")
        self.assertEqual(json.loads(body)["error"], "authentication_required")

        status, headers, body = self.request(
            "/v1/stations/station-1/stock/diesel",
            cookie="fuelops_preview_session=viewer-session",
            authorization="Bearer attacker-controlled",
            principal=forged,
        )
        self.assertEqual(status, "200 OK")
        self.assertEqual(json.loads(body)["balance_litres"], "1.000")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn(b"synthetic-viewer-token", body)

        status, _, body = self.request(
            "/v1/stations/station-1/movements",
            cookie="fuelops_preview_session=viewer-session",
            query="product=diesel&limit=1",
        )
        self.assertEqual(status, "200 OK")
        page = json.loads(body)
        self.assertEqual(page["items"][0]["reference"], "synthetic-delivery")
        self.assertIsNone(page["next_cursor"])

        status, _, body = self.request(
            "/v1/stations/station-1/shifts",
            cookie="fuelops_preview_session=viewer-session",
            query="product=diesel",
        )
        self.assertEqual(status, "200 OK")
        self.assertEqual(json.loads(body)["items"], [])

        # A different verified tenant sees no facts even when station/product IDs match.
        status, _, body = self.request(
            "/v1/stations/station-1/stock/diesel",
            cookie="fuelops_preview_session=other-tenant-session",
        )
        self.assertEqual(status, "200 OK")
        self.assertEqual(json.loads(body)["balance_litres"], "0.000")
        status, _, body = self.request(
            "/v1/stations/station-1/movements",
            cookie="fuelops_preview_session=other-tenant-session",
            query="product=diesel",
        )
        self.assertEqual(json.loads(body)["items"], [])

        status, _, body = self.request(
            "/v1/stations/station-1/stock/diesel",
            cookie="fuelops_preview_session=other-station-session",
        )
        self.assertEqual(status, "403 Forbidden")
        self.assertEqual(json.loads(body)["error"], "station_forbidden")

        self.assertEqual(self.request(
            "/v1/stations/station-1/movements", method="POST",
            cookie="fuelops_preview_session=viewer-session",
        )[0], "405 Method Not Allowed")
        self.assertEqual(self.request("/v1/admin", cookie="fuelops_preview_session=viewer-session")[0],
                         "404 Not Found")

    def test_ambiguous_cookies_and_missing_sessions_fail_closed(self):
        for cookie in (
            None, "fuelops_preview_session=unknown",
            "fuelops_preview_session=viewer-session; fuelops_preview_session=other-tenant-session",
            "fuelops_preview_session=bad%20id",
        ):
            status, _, body = self.request(
                "/v1/stations/station-1/stock/diesel", cookie=cookie,
                authorization="Bearer synthetic-viewer-token",
            )
            self.assertEqual(status, "401 Unauthorized")
            self.assertEqual(json.loads(body)["error"], "authentication_required")

        self.assertNotIn("synthetic-viewer-token", json.dumps(self.events))
        self.assertNotIn("tenant-a", json.dumps(self.events))
        self.assertNotIn("station-1", json.dumps(self.events))


if __name__ == "__main__":
    unittest.main()
