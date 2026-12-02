"""Bounded HTTPS JWKS source for a statically trusted issuer.

The URI and hostname allowlist are deployment configuration, never token
input. The default transport uses certificate- and hostname-verified TLS,
does not follow redirects, and bounds socket-operation timeouts and response size. Tests inject a
fake connection; this module is never pointed at a live identity provider.
"""
import http.client
import ipaddress
import json
import math
import re
import ssl
from urllib.parse import urlsplit


_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_CONTENT_TYPES = frozenset(("application/json", "application/jwk-set+json"))


class JwksSourceError(Exception):
    """A generic JWKS retrieval or document error with no provider detail."""


def _host(value):
    if not isinstance(value, str) or not value or len(value) > 253:
        raise ValueError("invalid JWKS host")
    value = value.lower().rstrip(".")
    try:
        ipaddress.ip_address(value)
    except ValueError:
        pass
    else:
        raise ValueError("JWKS host must be a DNS name")
    labels = value.split(".")
    if len(labels) < 2 or any(not _HOST_LABEL.fullmatch(label) for label in labels):
        raise ValueError("invalid JWKS host")
    return value


def _https_endpoint(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 2048:
        raise ValueError("invalid HTTPS endpoint")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        raise ValueError("invalid HTTPS endpoint") from None
    if (parsed.scheme.lower() != "https" or not parsed.netloc or not hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.fragment or parsed.query or port not in (None, 443)):
        raise ValueError("invalid HTTPS endpoint")
    host = _host(hostname)
    path = parsed.path or "/"
    if (not path.startswith("/") or "\\" in path
            or any(ord(char) <= 0x20 or ord(char) == 0x7f for char in path)):
        raise ValueError("invalid HTTPS endpoint")
    return host, path


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(_value):
    raise ValueError("invalid JSON constant")


def _https_connection_factory(*, host, port, timeout, context):
    return http.client.HTTPSConnection(
        host, port=port, timeout=timeout, context=context,
    )


class HttpsJwksSource:
    """Fetch one fixed JWKS URI from an exact DNS allowlist over verified TLS.

    This callable can be injected into JwksVerifier(fetch_jwks=...). The
    issuer and JWKS URI must be selected by trusted application configuration.
    It performs one GET, rejects every redirect, and never accepts a URL from
    a JWT header or request. It has no discovery, proxy, cookie or auth flow.
    """

    def __init__(self, issuer, jwks_uri, *, allowed_hosts,
                 timeout_seconds=2.0, max_response_bytes=65536,
                 connection_factory=None):
        issuer_host, _ = _https_endpoint(issuer)
        jwks_host, request_path = _https_endpoint(jwks_uri)
        if (not isinstance(allowed_hosts, (list, tuple, set, frozenset))
                or not 1 <= len(allowed_hosts) <= 8):
            raise ValueError("invalid JWKS host allowlist")
        normalized = {_host(item) for item in allowed_hosts}
        if issuer_host not in normalized or jwks_host not in normalized:
            raise ValueError("JWKS endpoint is not allowlisted")
        if (isinstance(timeout_seconds, bool)
                or not isinstance(timeout_seconds, (int, float))
                or not math.isfinite(timeout_seconds)
                or not 0.1 <= timeout_seconds <= 5.0):
            raise ValueError("invalid JWKS timeout")
        if (isinstance(max_response_bytes, bool)
                or not isinstance(max_response_bytes, int)
                or not 1024 <= max_response_bytes <= 262144):
            raise ValueError("invalid JWKS response limit")
        if connection_factory is not None and not callable(connection_factory):
            raise ValueError("invalid JWKS transport")

        self.issuer = issuer
        self.host = jwks_host
        self.request_path = request_path
        self.timeout_seconds = float(timeout_seconds)
        self.max_response_bytes = max_response_bytes
        self.connection_factory = connection_factory or _https_connection_factory

    def __call__(self):
        connection = None
        try:
            context = ssl.create_default_context()
            if (context.verify_mode != ssl.CERT_REQUIRED
                    or not context.check_hostname):
                raise JwksSourceError()
            connection = self.connection_factory(
                host=self.host, port=443, timeout=self.timeout_seconds,
                context=context,
            )
            connection.request("GET", self.request_path, headers={
                "Accept": "application/jwk-set+json, application/json",
                "Accept-Encoding": "identity",
                "Cache-Control": "no-cache",
                "Connection": "close",
                "User-Agent": "FuelOps-synthetic-jwks/1.0",
            })
            response = connection.getresponse()
            if response.status != 200:
                raise JwksSourceError()

            content_type = response.getheader("Content-Type")
            if (not isinstance(content_type, str)
                    or content_type.split(";", 1)[0].strip().lower()
                    not in _CONTENT_TYPES):
                raise JwksSourceError()
            content_encoding = response.getheader("Content-Encoding")
            if content_encoding not in (None, "", "identity"):
                raise JwksSourceError()

            content_length = response.getheader("Content-Length")
            if content_length is not None:
                if (not isinstance(content_length, str)
                        or not content_length.isascii()
                        or not content_length.isdigit()
                        or int(content_length) > self.max_response_bytes):
                    raise JwksSourceError()

            body = response.read(self.max_response_bytes + 1)
            if not isinstance(body, bytes) or not 1 <= len(body) <= self.max_response_bytes:
                raise JwksSourceError()
            if content_length is not None and len(body) != int(content_length):
                raise JwksSourceError()

            document = json.loads(
                body.decode("utf-8"),
                object_pairs_hook=_unique_object,
                parse_constant=_reject_constant,
            )
            if not isinstance(document, dict):
                raise JwksSourceError()
            return document
        except Exception:
            # Do not leak DNS, TLS, HTTP, parser or provider-specific details.
            raise JwksSourceError("jwks_source_unavailable") from None
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass
