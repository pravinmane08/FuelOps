"""Synthetic archive hashing and Ed25519 backup-manifest contracts."""
import base64
import hashlib
import io
import unittest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from postgres.backup_integrity import (
    BackupIntegrityError,
    create_signed_backup_manifest,
    verify_signed_backup_manifest,
)


KEY_ID = "signing-key-synthetic-ci"


def metadata(**overrides):
    value = {
        "backup_id": "backup-synthetic-primary",
        "created_at": "2026-12-02T11:30:00Z",
        "recovery_point_at": "2026-12-02T11:29:00Z",
        "region": "region-a",
        "failure_domain": "domain-a",
        "encrypted": True,
        "key_ref": "key-synthetic-ci",
        "wal_contiguous": True,
        "restore_verified_at": "2026-12-02T11:45:00Z",
        "restore_duration_seconds": 12,
    }
    value.update(overrides)
    return value


class BackupIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.private_key = Ed25519PrivateKey.generate()
        self.public_key = self.private_key.public_key()
        self.payload = b"synthetic-fuelops-backup-archive\x00\x01\x02"

    def sign(self, payload=None, manifest_metadata=None, **kwargs):
        return create_signed_backup_manifest(
            io.BytesIO(self.payload if payload is None else payload),
            metadata() if manifest_metadata is None else manifest_metadata,
            signing_key=self.private_key,
            signing_key_id=KEY_ID,
            **kwargs,
        )

    def verify(self, envelope, payload=None, **kwargs):
        return verify_signed_backup_manifest(
            io.BytesIO(self.payload if payload is None else payload),
            envelope,
            trusted_public_keys={KEY_ID: self.public_key},
            **kwargs,
        )

    def test_signed_manifest_verifies_actual_archive_bytes(self):
        envelope = self.sign()
        result = self.verify(envelope)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["manifest"]["size_bytes"], len(self.payload))
        self.assertEqual(
            result["manifest"]["sha256"],
            hashlib.sha256(self.payload).hexdigest(),
        )
        self.assertEqual(
            set(envelope),
            {"version", "algorithm", "key_id", "manifest", "signature"},
        )
        self.assertNotIn("private_key", envelope)

    def test_tampered_archive_is_rejected_after_valid_signature(self):
        envelope = self.sign()
        with self.assertRaisesRegex(
            BackupIntegrityError, "backup_artifact_digest_mismatch",
        ):
            self.verify(envelope, self.payload + b"tampered")

    def test_tampered_manifest_is_rejected_by_signature(self):
        envelope = self.sign()
        envelope["manifest"]["region"] = "region-b"
        with self.assertRaisesRegex(
            BackupIntegrityError, "backup_manifest_signature_invalid",
        ):
            self.verify(envelope)

    def test_tampered_signature_is_rejected(self):
        envelope = self.sign()
        envelope["signature"] = base64.b64encode(b"x" * 64).decode("ascii")
        with self.assertRaisesRegex(
            BackupIntegrityError, "backup_manifest_signature_invalid",
        ):
            self.verify(envelope)

    def test_unknown_signing_key_is_rejected(self):
        envelope = self.sign()
        with self.assertRaisesRegex(
            BackupIntegrityError, "backup_manifest_signing_key_untrusted",
        ):
            verify_signed_backup_manifest(
                io.BytesIO(self.payload), envelope, trusted_public_keys={},
            )

    def test_extra_envelope_fields_are_rejected(self):
        envelope = self.sign()
        envelope["private_key"] = "must-not-be-accepted"
        with self.assertRaisesRegex(
            ValueError, "backup_manifest_envelope_shape_invalid",
        ):
            self.verify(envelope)

    def test_metadata_shape_and_restore_pair_are_strict(self):
        invalid = metadata(extra="field")
        with self.assertRaisesRegex(
            ValueError, "backup_manifest_metadata_shape_invalid",
        ):
            self.sign(manifest_metadata=invalid)
        invalid = metadata(restore_verified_at=None)
        with self.assertRaisesRegex(
            ValueError, "backup_manifest_restore_pair_invalid",
        ):
            self.sign(manifest_metadata=invalid)

    def test_invalid_timestamp_order_is_rejected(self):
        invalid = metadata(recovery_point_at="2026-12-02T11:31:00Z")
        with self.assertRaisesRegex(
            ValueError, "backup_manifest_timestamp_order_invalid",
        ):
            self.sign(manifest_metadata=invalid)

    def test_empty_artifact_is_rejected(self):
        with self.assertRaisesRegex(BackupIntegrityError, "backup_artifact_empty"):
            self.sign(payload=b"")

    def test_artifact_size_limit_is_enforced(self):
        with self.assertRaisesRegex(
            BackupIntegrityError, "backup_artifact_size_limit_exceeded",
        ):
            self.sign(max_artifact_bytes=4)

    def test_non_binary_stream_is_rejected_without_details(self):
        class TextStream:
            def read(self, _size):
                return "not-bytes"

        with self.assertRaisesRegex(
            BackupIntegrityError, "backup_artifact_read_failed",
        ):
            create_signed_backup_manifest(
                TextStream(), metadata(), signing_key=self.private_key,
                signing_key_id=KEY_ID,
            )

    def test_stream_is_not_closed_by_signer_or_verifier(self):
        source = io.BytesIO(self.payload)
        envelope = create_signed_backup_manifest(
            source, metadata(), signing_key=self.private_key,
            signing_key_id=KEY_ID,
        )
        self.assertFalse(source.closed)
        restored = io.BytesIO(self.payload)
        verify_signed_backup_manifest(
            restored, envelope, trusted_public_keys={KEY_ID: self.public_key},
        )
        self.assertFalse(restored.closed)

    def test_signing_key_and_key_identifier_are_required(self):
        with self.assertRaisesRegex(
            ValueError, "backup_manifest_signing_key_invalid",
        ):
            create_signed_backup_manifest(
                io.BytesIO(self.payload), metadata(), signing_key=b"not-a-key",
                signing_key_id=KEY_ID,
            )
        with self.assertRaisesRegex(
            ValueError, "backup_manifest_signing_key_id_invalid",
        ):
            create_signed_backup_manifest(
                io.BytesIO(self.payload), metadata(), signing_key=self.private_key,
                signing_key_id="untrusted label",
            )


if __name__ == "__main__":
    unittest.main()
