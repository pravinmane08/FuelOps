"""Synthetic contracts for signed archive-absence authorization."""
import base64
from datetime import datetime, timedelta, timezone
import unittest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from postgres.backup_absence_attestation import (
    SyntheticArchiveAbsenceAttestor, canonical_attestation_bytes,
)


class AbsenceAttestationTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 3, 2, 0, tzinfo=timezone.utc)
        self.signer = Ed25519PrivateKey.generate()
        self.reference = {
            "backup_id": "backup-synthetic-01", "key_id": "backup-key-01",
            "manifest_sha256": "a" * 64, "artifact_sha256": "b" * 64,
            "retained_until": self.now + timedelta(days=1),
        }
        self.statement = {
            "event": "archive_absence_v1", "result": "archive_absent",
            "backup_id": self.reference["backup_id"],
            "catalog_key_id": self.reference["key_id"],
            "manifest_sha256": self.reference["manifest_sha256"],
            "artifact_sha256": self.reference["artifact_sha256"],
            "observed_at": self.now.isoformat(), "nonce": "synthetic_nonce_1234567890",
        }
        self.attestation = {
            "key_id": "inventory-key-01", "statement": self.statement,
            "signature": base64.urlsafe_b64encode(
                self.signer.sign(canonical_attestation_bytes(self.statement))
            ).decode("ascii").rstrip("="),
        }

    def make_authorizer(self, attestation=None, clock=None):
        return SyntheticArchiveAbsenceAttestor(
            {"inventory-key-01": self.signer.public_key()},
            attestation_provider=lambda reference: self.attestation if attestation is None else attestation,
            clock=clock or (lambda: self.now),
        )

    def test_exact_signed_reference_authorizes(self):
        self.assertEqual(self.make_authorizer()(self.reference),
                         {"authorized": True, "reason_code": "archive_absent"})

    def test_tampered_signature_denied(self):
        bad = dict(self.attestation, signature="A" * 86)
        self.assertFalse(self.make_authorizer(bad)(self.reference)["authorized"])

    def test_noncanonical_base64_signature_denied(self):
        bad = dict(self.attestation, signature=self.attestation["signature"] + "!")
        self.assertFalse(self.make_authorizer(bad)(self.reference)["authorized"])

    def test_reference_digest_mismatch_denied(self):
        statement = dict(self.statement, artifact_sha256="c" * 64)
        bad = dict(self.attestation, statement=statement, signature=base64.urlsafe_b64encode(
            self.signer.sign(canonical_attestation_bytes(statement))).decode().rstrip("="))
        self.assertFalse(self.make_authorizer(bad)(self.reference)["authorized"])

    def test_present_result_denied(self):
        statement = dict(self.statement, result="archive_present")
        bad = dict(self.attestation, statement=statement, signature=base64.urlsafe_b64encode(
            self.signer.sign(canonical_attestation_bytes(statement))).decode().rstrip("="))
        self.assertFalse(self.make_authorizer(bad)(self.reference)["authorized"])

    def test_stale_attestation_denied(self):
        old = dict(self.statement, observed_at=(self.now-timedelta(minutes=6)).isoformat())
        bad = dict(self.attestation, statement=old, signature=base64.urlsafe_b64encode(
            self.signer.sign(canonical_attestation_bytes(old))).decode().rstrip("="))
        self.assertFalse(self.make_authorizer(bad)(self.reference)["authorized"])

    def test_future_attestation_denied(self):
        future = dict(self.statement, observed_at=(self.now+timedelta(seconds=1)).isoformat())
        bad = dict(self.attestation, statement=future, signature=base64.urlsafe_b64encode(
            self.signer.sign(canonical_attestation_bytes(future))).decode().rstrip("="))
        self.assertFalse(self.make_authorizer(bad)(self.reference)["authorized"])

    def test_nonce_is_single_use(self):
        authorizer = self.make_authorizer()
        self.assertTrue(authorizer(self.reference)["authorized"])
        self.assertFalse(authorizer(self.reference)["authorized"])

    def test_unknown_inventory_signer_denied(self):
        bad = dict(self.attestation, key_id="unknown")
        self.assertFalse(self.make_authorizer(bad)(self.reference)["authorized"])

    def test_provider_failure_denied(self):
        authorizer = SyntheticArchiveAbsenceAttestor(
            {"inventory-key-01": self.signer.public_key()},
            attestation_provider=lambda reference: (_ for _ in ()).throw(RuntimeError()),
            clock=lambda: self.now,
        )
        self.assertFalse(authorizer(self.reference)["authorized"])

    def test_noncanonical_statement_rejected(self):
        with self.assertRaises(ValueError):
            canonical_attestation_bytes({"bad": float("nan")})


    def test_injected_durable_nonce_claim_is_used(self):
        claims = []
        def claim(nonce, *, expires_at):
            claims.append((nonce, expires_at))
            return True
        authorizer = SyntheticArchiveAbsenceAttestor(
            {"inventory-key-01": self.signer.public_key()},
            attestation_provider=lambda reference: self.attestation,
            clock=lambda: self.now,
            nonce_claim=claim,
        )
        self.assertTrue(authorizer(self.reference)["authorized"])
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0][0], self.statement["nonce"])
        self.assertEqual(claims[0][1], self.now + timedelta(minutes=5))

    def test_durable_nonce_claim_failure_fails_closed(self):
        authorizer = SyntheticArchiveAbsenceAttestor(
            {"inventory-key-01": self.signer.public_key()},
            attestation_provider=lambda reference: self.attestation,
            clock=lambda: self.now,
            nonce_claim=lambda nonce, *, expires_at: False,
        )
        self.assertFalse(authorizer(self.reference)["authorized"])


if __name__ == "__main__":
    unittest.main()
