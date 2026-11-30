"""Synthetic same-origin host for the authenticated read-only dashboard preview.

This is a test/reference composition, not a production session implementation,
web server, deployment configuration or credential issuer. A trusted injected
resolver maps an opaque synthetic session ID to a token for VerifiedIdentityMiddleware.
Request Authorization, principal and identity headers are never trusted.
"""
import re
from http.cookies import CookieError, SimpleCookie
from pathlib import Path

from stock_api import json_response

SESSION_COOKIE = "fuelops_preview_session"
_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_ASSETS = {
    "/": ("dashboard-api-preview.html", "text/html; charset=utf-8"),
    "/dashboard-api-preview.html": ("dashboard-api-preview.html", "text/html; charset=utf-8"),
    "/dashboard-api-preview.mjs": ("dashboard-api-preview.mjs", "text/javascript; charset=utf-8"),
    "/dashboard-read-client.mjs": ("dashboard-read-client.mjs", "text/javascript; charset=utf-8"),
    "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
}
_SECURITY_HEADERS = [
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; "
     "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"),
]


def _session_id(header):
    if not isinstance(header, str) or len(header) > 4096:
        return None
    if len(re.findall(r"(?:^|;\s*)" + SESSION_COOKIE + r"=", header)) != 1:
        return None
    try:
        cookies = SimpleCookie()
        cookies.load(header)
        morsel = cookies.get(SESSION_COOKIE)
    except CookieError:
        return None
    value = morsel.value if morsel is not None else None
    return value if isinstance(value, str) and _SESSION_ID.fullmatch(value) else None


def _dashboard_route(path):
    parts = path.strip("/").split("/")
    if len(parts) == 4 and parts[:2] == ["v1", "stations"] and parts[3] in ("movements", "shifts"):
        return True
    return len(parts) == 5 and parts[:2] == ["v1", "stations"] and parts[3] == "stock"


def application(dashboard_app, web_root, resolve_session):
    """Serve an asset allowlist and proxy only GET dashboard reads.

    The resolver authenticates an opaque synthetic session ID and returns a
    token for the existing cryptographic verifier. Session issuance, cookie
    flags, TLS, rotation and production storage are deliberately external.
    """
    if not callable(dashboard_app) or not callable(resolve_session):
        raise ValueError("dashboard app and session resolver must be callable")
    root = Path(web_root)
    assets = {
        path: (content_type, (root / filename).read_bytes())
        for path, (filename, content_type) in _ASSETS.items()
    }

    def app(environ, start_response):
        path = environ.get("PATH_INFO", "")
        method = environ.get("REQUEST_METHOD", "")
        def secure_start(status, headers, exc_info=None):
            security_names = {name.lower() for name, _ in _SECURITY_HEADERS}
            filtered = [(name, value) for name, value in headers
                        if name.lower() not in security_names]
            merged = [*filtered, *_SECURITY_HEADERS]
            if exc_info is None:
                return start_response(status, merged)
            return start_response(status, merged, exc_info)

        if path in assets:
            if method != "GET":
                return json_response(secure_start, "405 Method Not Allowed",
                                     {"error": "method_not_allowed"})
            content_type, body = assets[path]
            secure_start("200 OK", [
                ("Content-Type", content_type), ("Content-Length", str(len(body))),
            ])
            return [body]

        if not _dashboard_route(path):
            return json_response(secure_start, "404 Not Found", {"error": "not_found"})
        if method != "GET":
            return json_response(secure_start, "405 Method Not Allowed",
                                 {"error": "method_not_allowed"})

        trusted = environ.copy()
        trusted.pop("fuelops.principal", None)
        trusted.pop("HTTP_AUTHORIZATION", None)
        trusted.pop("HTTP_COOKIE", None)
        session_id = _session_id(environ.get("HTTP_COOKIE"))
        try:
            token = resolve_session(session_id) if session_id is not None else None
        except Exception:
            return json_response(secure_start, "503 Service Unavailable",
                                 {"error": "session_unavailable"})
        if (isinstance(token, str) and 0 < len(token) <= 8192
                and not any(character.isspace() for character in token)):
            trusted["HTTP_AUTHORIZATION"] = "Bearer " + token
        return dashboard_app(trusted, secure_start)

    return app
