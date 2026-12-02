"""Synthetic HTTPS JWKS transport tests. No network or live issuer is used."""
import json
import ssl
import unittest

from https_jwks_source import HttpsJwksSource, JwksSourceError


ISSUER = "https://issuer.synthetic.invalid"
JWKS_URI = "https://keys.synthetic.invalid/.well-known/jwks.json"
HOSTS = ("issuer.synthetic.invalid", "keys.synthetic.invalid")


class FakeResponse:
    def __init__(self, body=b'{"keys":[]}', *, status=200, headers=None):
        self.body = body
        self.status = status
        self.headers = {
            "Content-Type": "application/jwk-set+json",
            "Content-Length": str(len(body)),
        }
        self.headers.update(headers or {})
        self.read_limit = None

    def getheader(self, name):
        return self.headers.get(name)

    def read(self, limit):
        self.read_limit = limit
        return self.body[:limit]


class FakeConnection:
    def __init__(self, response):
        self.response = response
        self.request_args = None
        self.closed = False
        self.response_calls = 0

    def request(self, method, path, *, headers):
        self.request_args = (method, path, dict(headers))

    def getresponse(self):
        self.response_calls += 1
        return self.response

    def close(self):
        self.closed = True


class HttpsJwksSourceTests(unittest.TestCase):
    def make_source(self, response=None, *, body=None, **kwargs):
        if response is None:
            response = FakeResponse(body if body is not None else b'{"keys":[]}')
        connection = FakeConnection(response)
        calls = []

        def factory(**options):
            calls.append(options)
            return connection

        source = HttpsJwksSource(
            ISSUER, JWKS_URI, allowed_hosts=HOSTS,
            connection_factory=factory, **kwargs,
        )
        return source, connection, calls

    def test_fetches_fixed_uri_over_verified_tls_with_bounded_headers(self):
        body = b'{"keys":[{"kid":"synthetic-key"}]}'
        source, connection, calls = self.make_source(
            FakeResponse(body, headers={"Content-Type": "application/json; charset=utf-8"}),
        )

        self.assertEqual(source(), {"keys": [{"kid": "synthetic-key"}]})
        self.assertEqual(len(calls), 1)
        options = calls[0]
        self.assertEqual(options["host"], "keys.synthetic.invalid")
        self.assertEqual(options["port"], 443)
        self.assertEqual(options["timeout"], 2.0)
        self.assertEqual(options["context"].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(options["context"].check_hostname)
        method, path, headers = connection.request_args
        self.assertEqual((method, path), ("GET", "/.well-known/jwks.json"))
        self.assertEqual(headers["Accept-Encoding"], "identity")
        self.assertEqual(headers["Cache-Control"], "no-cache")
        self.assertEqual(headers["Connection"], "close")
        self.assertNotIn("Authorization", headers)
        self.assertTrue(connection.closed)

    def test_redirect_is_rejected_without_following_it(self):
        source, connection, _ = self.make_source(
            FakeResponse(b"", status=302, headers={"Location": "https://evil.synthetic.invalid/keys"}),
        )
        with self.assertRaisesRegex(JwksSourceError, "^jwks_source_unavailable$"):
            source()
        self.assertEqual(connection.response_calls, 1)
        self.assertTrue(connection.closed)

    def test_non_success_http_status_is_rejected(self):
        for status in (301, 401, 404, 500):
            with self.subTest(status=status):
                source, connection, _ = self.make_source(FakeResponse(status=status))
                with self.assertRaises(JwksSourceError):
                    source()
                self.assertTrue(connection.closed)

    def test_rejects_unexpected_content_type_or_compression(self):
        variants = (
            {"Content-Type": "text/html"},
            {"Content-Type": "application/jsonp"},
            {"Content-Encoding": "gzip"},
        )
        for headers in variants:
            with self.subTest(headers=headers):
                source, connection, _ = self.make_source(FakeResponse(headers=headers))
                with self.assertRaises(JwksSourceError):
                    source()
                self.assertTrue(connection.closed)

    def test_rejects_oversized_or_inconsistent_content_length(self):
        body = b'{"keys":[]}'
        for headers in (
            {"Content-Length": "999999"},
            {"Content-Length": "not-a-number"},
            {"Content-Length": str(len(body) + 1)},
        ):
            with self.subTest(headers=headers):
                source, connection, _ = self.make_source(
                    FakeResponse(body, headers=headers), max_response_bytes=1024,
                )
                with self.assertRaises(JwksSourceError):
                    source()
                self.assertTrue(connection.closed)

    def test_rejects_body_over_limit_and_empty_body(self):
        for body in (b"x" * 1025, b""):
            with self.subTest(size=len(body)):
                response = FakeResponse(body)
                source, connection, _ = self.make_source(
                    response, max_response_bytes=1024,
                )
                with self.assertRaises(JwksSourceError):
                    source()
                if body:
                    self.assertIsNone(response.read_limit, "declared oversized bodies are rejected before reading")
                else:
                    self.assertEqual(response.read_limit, 1025)
                self.assertTrue(connection.closed)

    def test_rejects_invalid_utf8_json_duplicate_keys_and_non_object(self):
        for body in (
            b"\xff",
            b"{",
            b'{"keys":[],"keys":[]}',
            b"[]",
            b'{"keys":NaN}',
        ):
            with self.subTest(body=body):
                source, connection, _ = self.make_source(body=body)
                with self.assertRaises(JwksSourceError):
                    source()
                self.assertTrue(connection.closed)

    def test_transport_errors_are_generic_and_connection_is_closed(self):
        connection = FakeConnection(FakeResponse())

        def broken_factory(**_options):
            return connection

        def broken_request(*_args, **_kwargs):
            raise RuntimeError("synthetic-private-dns-or-tls-detail")

        connection.request = broken_request
        source = HttpsJwksSource(
            ISSUER, JWKS_URI, allowed_hosts=HOSTS,
            connection_factory=broken_factory,
        )
        with self.assertRaisesRegex(JwksSourceError, "^jwks_source_unavailable$") as caught:
            source()
        self.assertNotIn("synthetic-private-dns-or-tls-detail", str(caught.exception))
        self.assertTrue(connection.closed)

    def test_connection_is_closed_when_factory_fails(self):
        def broken_factory(**_options):
            raise RuntimeError("synthetic-private-transport-detail")

        source = HttpsJwksSource(
            ISSUER, JWKS_URI, allowed_hosts=HOSTS,
            connection_factory=broken_factory,
        )
        with self.assertRaises(JwksSourceError) as caught:
            source()
        self.assertNotIn("synthetic-private-transport-detail", str(caught.exception))

    def test_configuration_rejects_http_userinfo_ports_queries_and_untrusted_hosts(self):
        invalid = (
            {"issuer": "http://issuer.synthetic.invalid"},
            {"jwks_uri": "http://keys.synthetic.invalid/keys"},
            {"jwks_uri": "https://user@keys.synthetic.invalid/keys"},
            {"jwks_uri": "https://keys.synthetic.invalid:8443/keys"},
            {"jwks_uri": "https://keys.synthetic.invalid/keys?token=synthetic"},
            {"jwks_uri": "https://evil.synthetic.invalid/keys"},
            {"allowed_hosts": ("*.synthetic.invalid", "issuer.synthetic.invalid")},
            {"allowed_hosts": ("issuer.synthetic.invalid",)},
        )
        for change in invalid:
            with self.subTest(change=change):
                options = {
                    "issuer": ISSUER, "jwks_uri": JWKS_URI,
                    "allowed_hosts": HOSTS,
                }
                options.update(change)
                with self.assertRaises(ValueError):
                    HttpsJwksSource(**options)

    def test_configuration_bounds_timeout_and_response_size(self):
        for kwargs in (
            {"timeout_seconds": 0},
            {"timeout_seconds": 5.1},
            {"timeout_seconds": float("inf")},
            {"max_response_bytes": 0},
            {"max_response_bytes": 262145},
            {"max_response_bytes": True},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                HttpsJwksSource(ISSUER, JWKS_URI, allowed_hosts=HOSTS, **kwargs)


if __name__ == "__main__":
    unittest.main()
