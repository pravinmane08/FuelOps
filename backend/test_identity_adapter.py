"""Synthetic tests for the verified-claims WSGI boundary.

The verifier is a deterministic test double, not a token decoder or a real
identity provider. No real credentials or station data are used.
"""
from io import BytesIO
import json
import sqlite3
import unittest

from identity_adapter import TokenVerificationError, VerifiedIdentityMiddleware
from stock_api import Principal, StockStore, application


class IdentityAdapterTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.claims = {
            "iss": "https://issuer.synthetic.invalid",
            "aud": "fuelops-synthetic",
            "exp": 2000,
            "nbf": 900,
            "sub": "operator-1",
            "tenant": "tenant-a",
            "role": "operator",
            "stations": ["station-1"],
        }
        self.tokens = {
            "synthetic-operator": dict(self.claims),
            "synthetic-viewer": dict(self.claims, sub="viewer-1", role="viewer"),
            "synthetic-other": dict(self.claims, sub="operator-2", tenant="tenant-b"),
        }
        self.verified = []

        def verifier(token):
            self.verified.append(token)
            if token not in self.tokens:
                raise TokenVerificationError()
            return self.tokens[token]

        self.app = VerifiedIdentityMiddleware(
            application(StockStore(self.db)), verifier,
            issuer=self.claims["iss"], audience=self.claims["aud"], clock=lambda: 1000,
        )

    def tearDown(self):
        self.db.close()

    def request(self, method="GET", path="/v1/stations/station-1/stock/diesel",
                token="synthetic-operator", payload=None, key=None, **extra):
        raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
        env = {
            "REQUEST_METHOD": method, "PATH_INFO": path,
            "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(raw)),
            "wsgi.input": BytesIO(raw),
        }
        if token is not None:
            env["HTTP_AUTHORIZATION"] = "Bearer " + token
        if key is not None:
            env["HTTP_IDEMPOTENCY_KEY"] = key
        env.update(extra)
        response = []
        body = b"".join(self.app(env, lambda status, headers: response.append((status, headers))))
        return response[0][0], json.loads(body)

    def movement(self, token="synthetic-operator", key="receipt-001", **extra):
        return self.request(
            "POST", "/v1/stations/station-1/movements", token,
            {"product": "diesel", "kind": "RECEIPT",
             "quantity_litres": "10.000", "reference": "synthetic-delivery-001"},
            key, **extra,
        )

    def test_verified_claims_authenticate_and_preserve_idempotency(self):
        status, movement = self.movement()
        self.assertEqual(status, "201 Created")
        self.assertEqual((movement["tenant"], movement["actor"]), ("tenant-a", "operator-1"))
        self.assertEqual(self.movement(), ("200 OK", movement))
        self.assertEqual(self.request()[1]["balance_litres"], "10.000")
        self.assertEqual(self.verified, ["synthetic-operator"] * 3)

    def test_missing_invalid_or_malformed_bearer_fails_closed(self):
        forged = Principal("tenant-a", "forged", "supervisor", frozenset(("station-1",)))
        for token in (None, "unknown-synthetic-token", "synthetic operator"):
            with self.subTest(token=token):
                status, body = self.request(token=token, **{"fuelops.principal": forged})
                self.assertEqual((status, body), ("401 Unauthorized",
                                                  {"error": "authentication_required"}))
                self.assertNotIn("synthetic", json.dumps(body))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM stock_movement").fetchone()[0], 0)

    def test_headers_and_preexisting_principal_cannot_override_verified_scope(self):
        forged = Principal("tenant-b", "forged", "supervisor", frozenset(("station-2",)))
        status, movement = self.movement(**{
            "fuelops.principal": forged,
            "HTTP_X_TENANT": "tenant-b", "HTTP_X_ACTOR": "forged",
            "HTTP_X_ROLE": "supervisor", "HTTP_X_STATION": "station-2",
        })
        self.assertEqual(status, "201 Created")
        self.assertEqual((movement["tenant"], movement["actor"]), ("tenant-a", "operator-1"))
        self.assertEqual(self.request(path="/v1/stations/station-2/stock/diesel")[0],
                         "403 Forbidden")
        self.assertEqual(self.request(token="synthetic-other")[1]["balance_litres"], "0.000")

    def test_verified_role_still_enforces_rbac(self):
        self.assertEqual(self.request(token="synthetic-viewer")[0], "200 OK")
        self.assertEqual(self.movement(token="synthetic-viewer")[0], "403 Forbidden")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM stock_movement").fetchone()[0], 0)

    def test_invalid_issuer_audience_and_time_claims_are_rejected(self):
        variants = (
            {"iss": "https://other.synthetic.invalid"},
            {"aud": "other-audience"}, {"aud": ["other-audience", 7]},
            {"exp": 1000}, {"exp": True}, {"exp": "2000"},
            {"nbf": 1001}, {"nbf": float("inf")},
        )
        for change in variants:
            with self.subTest(change=change):
                self.tokens["synthetic-operator"] = dict(self.claims, **change)
                self.assertEqual(self.request()[0], "401 Unauthorized")
        self.tokens["synthetic-operator"] = dict(self.claims, aud=["other", "fuelops-synthetic"])
        self.assertEqual(self.request()[0], "200 OK")

    def test_invalid_scope_claims_are_rejected(self):
        variants = (
            {"sub": ""}, {"tenant": "tenant/a"}, {"role": "admin"},
            {"stations": []}, {"stations": ["station-1", "station-1"]},
            {"stations": ["station/1"]}, {"stations": "station-1"},
            {"stations": ["station-%d" % i for i in range(101)]},
        )
        for change in variants:
            with self.subTest(change=change):
                self.tokens["synthetic-operator"] = dict(self.claims, **change)
                self.assertEqual(self.request()[0], "401 Unauthorized")

    def test_configuration_is_required(self):
        with self.assertRaises(ValueError):
            VerifiedIdentityMiddleware(self.app, None, "issuer", "audience")
        with self.assertRaises(ValueError):
            VerifiedIdentityMiddleware(self.app, lambda token: {}, "", "audience")


if __name__ == "__main__":
    unittest.main()
