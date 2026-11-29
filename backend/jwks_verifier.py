"""Synthetic RS256/JWKS verifier for the verified-claims boundary.

The key source is injected and must be trusted by the caller. This module
never discovers an issuer, follows token-provided URLs, or fetches over the
network. It is a reference adapter, not production IdP configuration.
"""
import json
import math
import re
import threading
import time

import jwt

from identity_adapter import TokenVerificationError

KID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
PRIVATE_JWK_FIELDS = frozenset(("d", "p", "q", "dp", "dq", "qi", "oth"))


class JwksVerifier:
    """Verify RS256 tokens against a bounded, injected JWKS snapshot.

    A refresh failure invalidates the cache; expired keys are never used as a
    fallback. Unknown key IDs may trigger a refresh after the cooldown, so
    rotation is supported without allowing every unknown kid to fetch keys.
    The source must return a trusted public JWKS document, not token input.
    """

    def __init__(self, fetch_jwks, issuer, audience, *, ttl_seconds=300,
                 min_refresh_seconds=5, clock=time.monotonic):
        if not callable(fetch_jwks) or not callable(clock):
            raise ValueError("key source and clock must be callable")
        if not all(isinstance(value, str) and 0 < len(value) <= 512
                   for value in (issuer, audience)):
            raise ValueError("issuer and audience must be configured")
        if (isinstance(ttl_seconds, bool) or isinstance(min_refresh_seconds, bool)
                or not isinstance(ttl_seconds, (int, float))
                or not isinstance(min_refresh_seconds, (int, float))
                or not math.isfinite(ttl_seconds)
                or not math.isfinite(min_refresh_seconds)
                or not 1 <= min_refresh_seconds <= ttl_seconds <= 3600):
            raise ValueError("invalid cache timing")
        self.fetch_jwks = fetch_jwks
        self.issuer = issuer
        self.audience = audience
        self.ttl = ttl_seconds
        self.cooldown = min_refresh_seconds
        self.clock = clock
        self.lock = threading.Lock()
        self.keys = None
        self.expires_at = 0
        self.last_attempt = None

    @staticmethod
    def _kid(value):
        if not isinstance(value, str) or not KID.fullmatch(value):
            raise TokenVerificationError()
        return value

    def _refresh(self, now):
        self.last_attempt = now
        # Fail closed on outage, malformed documents, or partial key sets.
        self.keys = None
        self.expires_at = 0
        try:
            document = self.fetch_jwks()
            if not isinstance(document, dict):
                raise TokenVerificationError()
            entries = document.get("keys")
            if not isinstance(entries, list) or not 1 <= len(entries) <= 32:
                raise TokenVerificationError()
            keys = {}
            for entry in entries:
                if not isinstance(entry, dict):
                    raise TokenVerificationError()
                kid = self._kid(entry.get("kid"))
                if (kid in keys or entry.get("kty") != "RSA"
                        or entry.get("use", "sig") != "sig"
                        or entry.get("alg", "RS256") != "RS256"
                        or PRIVATE_JWK_FIELDS.intersection(entry)):
                    raise TokenVerificationError()
                key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(entry))
                if key.key_size < 2048:
                    raise TokenVerificationError()
                keys[kid] = key
        except Exception:
            # Do not expose provider errors, tokens, or key material.
            raise TokenVerificationError() from None
        self.keys = keys
        self.expires_at = now + self.ttl

    def _key_for(self, kid):
        with self.lock:
            now = self.clock()
            if (isinstance(now, bool) or not isinstance(now, (int, float))
                    or not math.isfinite(now)):
                raise TokenVerificationError()
            can_refresh = (self.last_attempt is None
                           or now - self.last_attempt >= self.cooldown)
            if self.keys is None or now >= self.expires_at:
                if not can_refresh:
                    raise TokenVerificationError()
                self._refresh(now)
            elif kid not in self.keys and can_refresh:
                self._refresh(now)
            key = self.keys.get(kid) if self.keys is not None else None
            if key is None:
                raise TokenVerificationError()
            return key

    def __call__(self, token):
        if not isinstance(token, str) or not 1 <= len(token) <= 8192:
            raise TokenVerificationError()
        try:
            # The header is untrusted: it selects only a locally configured
            # key ID and cannot supply an algorithm, URL, or key material.
            header = jwt.get_unverified_header(token)
            if (not isinstance(header, dict)
                    or set(header) - {"alg", "kid", "typ"}
                    or header.get("alg") != "RS256"
                    or header.get("typ", "JWT") != "JWT"):
                raise TokenVerificationError()
            kid = self._kid(header.get("kid"))
            key = self._key_for(kid)
            return jwt.decode(
                token, key, algorithms=["RS256"], issuer=self.issuer,
                audience=self.audience,
                options={"require": ["iss", "aud", "exp", "sub"]},
            )
        except (jwt.PyJWTError, TypeError, ValueError):
            raise TokenVerificationError() from None
