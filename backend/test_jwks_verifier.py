"""Synthetic RS256/JWKS rotation and outage contracts. No real keys or data."""
from io import BytesIO
import json
import sqlite3
import time
import unittest

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from identity_adapter import TokenVerificationError, VerifiedIdentityMiddleware
from jwks_verifier import JwksVerifier
from stock_api import StockStore, application


ISSUER = "https://issuer.synthetic.invalid"
AUDIENCE = "fuelops-synthetic"


class JwksVerifierTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Ephemeral test-only keys; never persisted or used outside this suite.
        cls.old = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.new = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        self.now = 100.0
        self.calls = 0
        self.document = {"keys": [self.jwk(self.old, "old")]}
        self.verifier = JwksVerifier(
            self.fetch, ISSUER, AUDIENCE, ttl_seconds=30,
            min_refresh_seconds=5, clock=lambda: self.now,
        )
        self.claims = {
            "iss": ISSUER, "aud": AUDIENCE, "sub": "operator-1",
            "tenant": "tenant-a", "role": "operator", "stations": ["station-1"],
            "exp": int(time.time()) + 3600,
        }

    @staticmethod
    def jwk(key, kid):
        result = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
        return dict(result, kid=kid, use="sig", alg="RS256")

    def fetch(self):
        self.calls += 1
        if isinstance(self.document, Exception):
            raise self.document
        return self.document

    def token(self, key=None, kid="old", claims=None, headers=None):
        return jwt.encode(
            dict(self.claims if claims is None else claims),
            key or self.old, algorithm="RS256",
            headers=dict({"kid": kid}, **(headers or {})),
        )

    def rejected(self, token):
        with self.assertRaises(TokenVerificationError):
            self.verifier(token)

    def test_signed_claims_and_cache(self):
        token = self.token()
        self.assertEqual(self.verifier(token)["tenant"], "tenant-a")
        self.assertEqual(self.verifier(token)["sub"], "operator-1")
        self.assertEqual(self.calls, 1)

    def test_signature_algorithm_header_and_claims_fail_closed(self):
        self.rejected(self.token(self.new))
        self.rejected(jwt.encode(self.claims, "synthetic-test-secret",
                                 algorithm="HS256", headers={"kid": "old"}))
        self.rejected(self.token(headers={"jku": "https://untrusted.invalid/keys"}))
        self.rejected(self.token(headers={"jwk": {"kty": "RSA"}}))
        self.rejected(self.token(kid="../bad"))
        self.rejected(self.token(headers={"typ": "other"}))
        self.rejected("not-a-token")
        for change in (
            {"iss": "https://other.synthetic.invalid"}, {"aud": "other"},
            {"exp": int(time.time()) - 1}, {"nbf": int(time.time()) + 3600},
        ):
            with self.subTest(change=change):
                self.rejected(self.token(claims=dict(self.claims, **change)))

    def test_rotation_unknown_kid_cooldown_and_expiry(self):
        self.verifier(self.token())
        self.document = {"keys": [self.jwk(self.new, "new")]}
        new_token = self.token(self.new, kid="new")
        self.rejected(new_token)
        self.assertEqual(self.calls, 1)
        self.now += 5
        self.assertEqual(self.verifier(new_token)["sub"], "operator-1")
        self.assertEqual(self.calls, 2)
        self.rejected(self.token())
        self.assertEqual(self.calls, 2)
        self.now += 30
        self.assertEqual(self.verifier(new_token)["sub"], "operator-1")
        self.assertEqual(self.calls, 3)

    def test_outage_invalidates_expired_cache_and_is_throttled(self):
        token = self.token()
        self.verifier(token)
        self.document = RuntimeError("synthetic provider outage")
        self.now += 30
        self.rejected(token)
        self.rejected(token)
        self.assertEqual(self.calls, 2)
        self.now += 5
        self.rejected(token)
        self.assertEqual(self.calls, 3)
        self.document = {"keys": [self.jwk(self.old, "old")]}
        self.now += 5
        self.assertEqual(self.verifier(token)["sub"], "operator-1")

    def test_invalid_jwks_documents_fail_closed(self):
        valid = self.jwk(self.old, "old")
        variants = (
            {}, {"keys": []}, {"keys": [valid, valid]},
            {"keys": [dict(valid, kty="oct")]},
            {"keys": [dict(valid, alg="HS256")]},
            {"keys": [dict(valid, use="enc")]},
            {"keys": [dict(valid, d="private-material")]},
            {"keys": [dict(valid, kid="bad/kid")]},
            {"keys": [dict(valid, n="invalid")]},
            {"keys": [valid] * 33},
        )
        for document in variants:
            with self.subTest(document=str(document)[:100]):
                self.document = document
                self.now += 5
                self.rejected(self.token())
                self.assertIsNone(self.verifier.keys)

    def test_middleware_scope_and_no_error_echo(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        app = VerifiedIdentityMiddleware(
            application(StockStore(db)), self.verifier, ISSUER, AUDIENCE,
        )

        def request(token, station="station-1"):
            env = {
                "REQUEST_METHOD": "GET",
                "PATH_INFO": "/v1/stations/" + station + "/stock/diesel",
                "wsgi.input": BytesIO(b""),
                "HTTP_AUTHORIZATION": "Bearer " + token,
                "HTTP_X_TENANT": "tenant-b",
            }
            response = []
            body = b"".join(app(env, lambda status, headers: response.append(status)))
            return response[0], json.loads(body)

        token = self.token()
        self.assertEqual(request(token)[0], "200 OK")
        self.assertEqual(request(token, "station-2")[0], "403 Forbidden")
        status, body = request(self.token(self.new))
        self.assertEqual((status, body), ("401 Unauthorized",
                                          {"error": "authentication_required"}))
        self.assertNotIn(token, json.dumps(body))

    def test_configuration_bounds(self):
        for kwargs in ({"ttl_seconds": 0}, {"min_refresh_seconds": 0},
                       {"ttl_seconds": 10, "min_refresh_seconds": 11}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                JwksVerifier(self.fetch, ISSUER, AUDIENCE, **kwargs)
        with self.assertRaises(ValueError):
            JwksVerifier(self.fetch, "", AUDIENCE)


if __name__ == "__main__":
    unittest.main()
