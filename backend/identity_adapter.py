"""Verified-claims boundary for the synthetic reference API.

The verifier is an injected trusted dependency, not a JWT decoder. It MUST
cryptographically verify the token signature, allowed algorithm and key
provenance (including rotation) before returning claims. Never pass a decoder
that merely parses a token. This module does not implement production OIDC.
"""
import math
import re
import time

from stock_api import ApiError, IDENTIFIER, Principal, ROLES, json_response


class TokenVerificationError(Exception):
    """The verifier rejected a token or its claims."""


def _identifier_claim(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise TokenVerificationError()
    return value


def _numeric_date(value):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value)):
        raise TokenVerificationError()
    return value


def principal_from_verified_claims(claims, issuer, audience, now):
    """Map already-verified claims to a bounded, scoped Principal.

    The verifier must authenticate the token before this function is called.
    Issuer, audience and time claims are checked again at this boundary.
    """
    if not isinstance(claims, dict) or claims.get("iss") != issuer:
        raise TokenVerificationError()
    aud = claims.get("aud")
    if isinstance(aud, str):
        audiences = [aud]
    elif isinstance(aud, list) and all(isinstance(item, str) for item in aud):
        audiences = aud
    else:
        raise TokenVerificationError()
    if audience not in audiences:
        raise TokenVerificationError()
    if _numeric_date(claims.get("exp")) <= now:
        raise TokenVerificationError()
    if "nbf" in claims and _numeric_date(claims["nbf"]) > now:
        raise TokenVerificationError()

    tenant = _identifier_claim(claims.get("tenant"))
    actor = _identifier_claim(claims.get("sub"))
    role = claims.get("role")
    if not isinstance(role, str) or role not in ROLES:
        raise TokenVerificationError()
    stations = claims.get("stations")
    if not isinstance(stations, list) or not 1 <= len(stations) <= 100:
        raise TokenVerificationError()
    scoped = [_identifier_claim(station) for station in stations]
    if len(set(scoped)) != len(scoped):
        raise TokenVerificationError()
    return Principal(tenant, actor, role, frozenset(scoped))


class VerifiedIdentityMiddleware:
    """Authenticate a Bearer token with an injected verifier before routing.

    The verifier receives the opaque token and returns verified claims, or
    raises TokenVerificationError. Unexpected verifier failures propagate to
    the hosting server rather than being misreported as authentication success.
    No token or claim is logged or returned in an error response.
    """

    def __init__(self, app, verifier, issuer, audience, clock=time.time):
        if not callable(verifier) or not callable(clock):
            raise ValueError("verifier and clock must be callable")
        if not all(isinstance(value, str) and 0 < len(value) <= 512
                   for value in (issuer, audience)):
            raise ValueError("issuer and audience must be configured")
        self.app = app
        self.verifier = verifier
        self.issuer = issuer
        self.audience = audience
        self.clock = clock

    def __call__(self, environ, start_response):
        # Never accept a caller-supplied principal or identity headers. Only
        # the verified claims below may populate the trusted WSGI slot.
        trusted = environ.copy()
        trusted.pop("fuelops.principal", None)
        try:
            header = environ.get("HTTP_AUTHORIZATION")
            if not isinstance(header, str) or len(header) > 8192:
                raise TokenVerificationError()
            match = re.fullmatch(r"Bearer ([^\\s]+)", header, re.IGNORECASE)
            if match is None:
                raise TokenVerificationError()
            claims = self.verifier(match.group(1))
            now = _numeric_date(self.clock())
            trusted["fuelops.principal"] = principal_from_verified_claims(
                claims, self.issuer, self.audience, now,
            )
        except TokenVerificationError:
            return json_response(start_response, "401 Unauthorized",
                                 {"error": "authentication_required"})
        return self.app(trusted, start_response)
