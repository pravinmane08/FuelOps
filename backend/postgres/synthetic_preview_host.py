"""Synthetic same-origin host for the read-only correction preview.

This is a test/reference composition, not a production session implementation,
web server, deployment configuration or credential issuer. A trusted injected
resolver maps an opaque, synthetic session ID to a token for the existing
verified-identity gateway. Request Authorization/identity headers are never
trusted. Only the four preview assets and GET API routes are exposed.
"""
import re
from http.cookies import CookieError, SimpleCookie
from pathlib import Path

from stock_api import json_response

SESSION_COOKIE = "fuelops_preview_session"
_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_ASSETS = {
    "/correction-preview.html": ("correction-preview.html", "text/html; charset=utf-8"),
    "/correction-preview.mjs": ("correction-preview.mjs", "text/javascript; charset=utf-8"),
    "/correction-read-client.mjs": ("correction-read-client.mjs", "text/javascript; charset=utf-8"),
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
    # Reject ambiguous duplicate session cookies and oversized/malformed input.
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


def application(correction_app, web_root, resolve_session):
    """Compose a GET-only preview with a trusted session-to-token resolver.

    The resolver is injected by the synthetic host and must authenticate an
    opaque session ID; it must not return request-provided bearer credentials.
    The existing correction gateway still verifies the returned token and
    enforces station/role scope. Session creation, cookie issuance, TLS,
    rotation and production storage are deliberately outside this contract.
    """
    if not callable(correction_app) or not callable(resolve_session):
        raise ValueError("correction app and session resolver must be callable")
    root = Path(web_root)
    assets = {
        path: (content_type, (root / filename).read_bytes())
        for path, (filename, content_type) in _ASSETS.items()
    }

    def app(environ, start_response):
        path = environ.get("PATH_INFO", "")
        method = environ.get("REQUEST_METHOD", "")
        if path in assets:
            if method != "GET":
                return json_response(start_response, "405 Method Not Allowed",
                                     {"error": "method_not_allowed"})
            content_type, body = assets[path]
            start_response("200 OK", [
                ("Content-Type", content_type), ("Content-Length", str(len(body))),
                *_SECURITY_HEADERS,
            ])
            return [body]

        if not path.startswith("/v1/"):
            return json_response(start_response, "404 Not Found", {"error": "not_found"})
        # This host is exclusively a read-only preview, even if the underlying
        # correction gateway also supports a command route.
        if method != "GET":
            return json_response(start_response, "405 Method Not Allowed",
                                 {"error": "method_not_allowed"})

        trusted = environ.copy()
        trusted.pop("fuelops.principal", None)
        trusted.pop("HTTP_AUTHORIZATION", None)
        trusted.pop("HTTP_COOKIE", None)
        session_id = _session_id(environ.get("HTTP_COOKIE"))
        token = resolve_session(session_id) if session_id is not None else None
        if isinstance(token, str) and 0 < len(token) <= 8192 and not any(c.isspace() for c in token):
            trusted["HTTP_AUTHORIZATION"] = "Bearer " + token

        def no_store(status, headers, exc_info=None):
            # The gateway's bounded JSON response must not be cached by a
            # browser or intermediary. Do not expose the session or token.
            filtered = [(name, value) for name, value in headers
                        if name.lower() not in {h.lower() for h, _ in _SECURITY_HEADERS}]
            if exc_info is None:
                return start_response(status, [*filtered, *_SECURITY_HEADERS])
            return start_response(status, [*filtered, *_SECURITY_HEADERS], exc_info)

        return correction_app(trusted, no_store)

    return app
