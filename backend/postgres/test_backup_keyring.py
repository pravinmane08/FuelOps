"""Synthetic Ed25519 backup-signing rotation contracts."""
import io
import unittest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from postgres.backup_integrity import (
    BackupIntegrityError,
    create_signed_backup_manifest,
)
from postgres.backup_keyring import SyntheticBackupSigningKeyring


PAYLOAD = b"synthetic-fuelops-key-rotation-archive"
KEY_ONE = "signing-key-synthetic-one"
KEY_TWO = "signing-key-synthetic-two"
KEY_THREE = "signing-key-synthetic-three"


def metadata():
    return {
        "backup_id": "backup-synthetic-key-rotation",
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


class SyntheticBackupSigningKeyringTests(unittest.TestCase):
    def setUp(self):
        self.key_one = Ed25519PrivateKey.generate()
        self.key_two = Ed25519PrivateKey.generate()
        self.key_three = Ed25519PrivateKey.generate()
        self.keyring = SyntheticBackupSigningKeyring(
            active_key_id=KEY_ONE,
            active_private_key=self.key_one,
        )

    def sign(self):
        return self.keyring.sign(io.BytesIO(PAYLOAD), metadata())

    def verify(self, envelope):
        return self.keyring.verify(io.BytesIO(PAYLOAD), envelope)

    def test_initial_key_signs_and_verifies(self):
        envelope = self.sign()
        self.assertEqual(envelope["key_id"], KEY_ONE)
        self.assertEqual(self.verify(envelope)["status"], "verified")

    def test_rotation_uses_new_signer_and_preserves_old_verification(self):
        old_envelope = self.sign()
        snapshot = self.keyring.rotate(KEY_TWO, self.key_two)
        new_envelope = self.sign()
        self.assertEqual(snapshot["active_key_id"], KEY_TWO)
        self.assertEqual(new_envelope["key_id"], KEY_TWO)
        self.assertEqual(self.verify(old_envelope)["key_id"], KEY_ONE)
        self.assertEqual(self.verify(new_envelope)["key_id"], KEY_TWO)

    def test_multiple_rotations_preserve_all_historical_public_keys(self):
        first = self.sign()
        self.keyring.rotate(KEY_TWO, self.key_two)
        second = self.sign()
        self.keyring.rotate(KEY_THREE, self.key_three)
        third = self.sign()
        self.assertEqual(self.verify(first)["key_id"], KEY_ONE)
        self.assertEqual(self.verify(second)["key_id"], KEY_TWO)
        self.assertEqual(self.verify(third)["key_id"], KEY_THREE)

    def test_duplicate_key_id_is_rejected_without_changing_active_key(self):
        self.keyring.rotate(KEY_TWO, self.key_two)
        with self.assertRaisesRegex(ValueError, "backup_keyring_key_id_duplicate"):
            self.keyring.rotate(KEY_TWO, self.key_three)
        self.assertEqual(self.keyring.snapshot()["active_key_id"], KEY_TWO)

    def test_public_key_reuse_under_new_id_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "backup_keyring_public_key_reused"):
            self.keyring.rotate(KEY_TWO, self.key_one)
        self.assertEqual(self.keyring.snapshot()["active_key_id"], KEY_ONE)

    def test_rotation_rejects_invalid_private_key(self):
        with self.assertRaisesRegex(ValueError, "backup_keyring_new_private_key_invalid"):
            self.keyring.rotate(KEY_TWO, b"not-a-key")

    def test_rotation_at_capacity_fails_closed(self):
        ring = SyntheticBackupSigningKeyring(
            active_key_id=KEY_ONE,
            active_private_key=self.key_one,
            max_trusted_keys=1,
        )
        with self.assertRaisesRegex(
            BackupIntegrityError, "backup_keyring_capacity_reached",
        ):
            ring.rotate(KEY_TWO, self.key_two)
        self.assertEqual(ring.snapshot()["active_key_id"], KEY_ONE)
        self.assertEqual(ring.snapshot()["trusted_key_count"], 1)

    def test_capacity_configuration_is_bounded(self):
        for invalid in (0, 17, True, 1.5):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(
                    ValueError, "backup_keyring_capacity_invalid",
                ):
                    SyntheticBackupSigningKeyring(
                        active_key_id=KEY_ONE,
                        active_private_key=self.key_one,
                        max_trusted_keys=invalid,
                    )

    def test_historical_trust_store_is_copied(self):
        historical = {KEY_TWO: self.key_two.public_key()}
        ring = SyntheticBackupSigningKeyring(
            active_key_id=KEY_ONE,
            active_private_key=self.key_one,
            trusted_public_keys=historical,
        )
        historical.clear()
        envelope = create_signed_backup_manifest(
            io.BytesIO(PAYLOAD), metadata(), signing_key=self.key_two,
            signing_key_id=KEY_TWO,
        )
        self.assertEqual(
            ring.verify(io.BytesIO(PAYLOAD), envelope)["key_id"], KEY_TWO,
        )
        self.assertIn(KEY_TWO, ring.snapshot()["trusted_key_ids"])
        self.assertEqual(ring.snapshot()["trusted_key_count"], 2)

    def test_snapshot_contains_only_opaque_ids_and_counts(self):
        snapshot = self.keyring.snapshot()
        self.assertEqual(
            set(snapshot),
            {
                "active_key_id", "trusted_key_ids",
                "trusted_key_count", "max_trusted_keys",
            },
        )
        self.assertNotIn("private_key", snapshot)
        self.assertNotIn("public_keys", snapshot)
        self.assertEqual(snapshot["trusted_key_ids"], (KEY_ONE,))

    def test_invalid_initial_active_key_is_rejected(self):
        with self.assertRaisesRegex(
            ValueError, "backup_keyring_active_private_key_invalid",
        ):
            SyntheticBackupSigningKeyring(
                active_key_id=KEY_ONE,
                active_private_key=b"not-a-key",
            )

    def test_initial_trust_key_conflict_is_rejected(self):
        with self.assertRaisesRegex(
            ValueError, "backup_keyring_active_key_conflict",
        ):
            SyntheticBackupSigningKeyring(
                active_key_id=KEY_ONE,
                active_private_key=self.key_one,
                trusted_public_keys={KEY_ONE: self.key_two.public_key()},
            )

    def test_duplicate_public_key_in_initial_trust_set_is_rejected(self):
        with self.assertRaisesRegex(
            ValueError, "backup_keyring_public_key_reused",
        ):
            SyntheticBackupSigningKeyring(
                active_key_id=KEY_ONE,
                active_private_key=self.key_one,
                trusted_public_keys={KEY_TWO: self.key_one.public_key()},
            )

    def test_invalid_trust_store_shape_is_rejected(self):
        with self.assertRaisesRegex(
            ValueError, "backup_keyring_trust_store_invalid",
        ):
            SyntheticBackupSigningKeyring(
                active_key_id=KEY_ONE,
                active_private_key=self.key_one,
                trusted_public_keys=[],
            )

    def test_non_ed25519_historical_key_is_rejected(self):
        with self.assertRaisesRegex(
            ValueError, "backup_keyring_public_key_invalid",
        ):
            SyntheticBackupSigningKeyring(
                active_key_id=KEY_ONE,
                active_private_key=self.key_one,
                trusted_public_keys={KEY_TWO: object()},
            )

    def test_initial_trust_set_over_capacity_is_rejected(self):
        with self.assertRaisesRegex(
            ValueError, "backup_keyring_capacity_exceeded",
        ):
            SyntheticBackupSigningKeyring(
                active_key_id=KEY_ONE,
                active_private_key=self.key_one,
                trusted_public_keys={KEY_TWO: self.key_two.public_key()},
                max_trusted_keys=1,
            )

    def test_unknown_historical_key_is_rejected(self):
        envelope = create_signed_backup_manifest(
            io.BytesIO(PAYLOAD), metadata(), signing_key=self.key_three,
            signing_key_id=KEY_THREE,
        )
        with self.assertRaisesRegex(
            BackupIntegrityError, "backup_manifest_signing_key_untrusted",
        ):
            self.verify(envelope)


if __name__ == "__main__":
    unittest.main()
