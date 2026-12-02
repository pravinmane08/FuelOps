"""Synthetic durable backup signing-key catalog and reference contracts."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import io
import os
import unittest
import uuid

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None

from postgres.backup_integrity import BackupIntegrityError
from postgres.backup_key_catalog import SyntheticBackupSigningKeyCatalog
from postgres.backup_integrity import create_signed_backup_manifest
from postgres.migrate import apply_migrations
from postgres.request_deadline import RequestDeadline


DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)
KEY_ONE = "signing-key-catalog-one"
KEY_TWO = "signing-key-catalog-two"
BACKUP_ONE = "backup-catalog-one"
PAYLOAD_ONE = b"synthetic-fuelops-backup-catalog-one"


def metadata(backup_id=BACKUP_ONE):
    return {
        "backup_id": backup_id,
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


class BackupKeyCatalogValidationTests(unittest.TestCase):
    def test_constructor_and_input_validation_happen_before_connection_lease(self):
        opened = []

        @contextmanager
        def scope(**_kwargs):
            opened.append(True)
            raise AssertionError("invalid input acquired a connection")
            yield

        with self.assertRaisesRegex(ValueError, "connection_scope_required"):
            SyntheticBackupSigningKeyCatalog(None)
        for value in (0, 17, True, 1.5):
            with self.subTest(max_keys=value), self.assertRaises(ValueError):
                SyntheticBackupSigningKeyCatalog(scope, max_keys=value)

        catalog = SyntheticBackupSigningKeyCatalog(scope)
        deadline = RequestDeadline(10)
        private_key = Ed25519PrivateKey.generate()
        invalid_calls = (
            lambda: catalog.register_public_key(
                "bad key id", private_key.public_key(), deadline=deadline,
            ),
            lambda: catalog.register_public_key(
                KEY_ONE, b"not-a-public-key", deadline=deadline,
            ),
            lambda: catalog.register_public_key(
                KEY_ONE, private_key.public_key(), deadline=None,
            ),
            lambda: catalog.record_verified_manifest(
                io.BytesIO(PAYLOAD_ONE), {}, retained_until=datetime.now(),
                deadline=deadline,
            ),
            lambda: catalog.release_manifest_reference(
                "bad backup id", authorize_release=lambda _value: {}, deadline=deadline,
            ),
            lambda: catalog.release_manifest_reference(
                BACKUP_ONE, authorize_release=None, deadline=deadline,
            ),
            lambda: catalog.revoke_compromised_key(
                KEY_ONE, authorize_compromise=None, deadline=deadline,
            ),
        )
        for call in invalid_calls:
            with self.subTest(call=call), self.assertRaises(ValueError):
                call()
        self.assertEqual(opened, [])


@unittest.skipUnless(
    ENABLED,
    "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database",
)
class PostgresBackupKeyCatalogTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_backup_keys_" + uuid.uuid4().hex
        self.admin = psycopg.connect(DSN, autocommit=True)
        self.admin.execute(
            sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema))
        )
        self.db = self.connect()
        apply_migrations(self.db, expected_schema=self.schema)

        @contextmanager
        def scope(*, deadline):
            deadline.remaining()
            connection = self.connect()
            try:
                yield connection
            finally:
                connection.close()

        self.scope = scope
        self.catalog = SyntheticBackupSigningKeyCatalog(scope)
        self.deadline = lambda: RequestDeadline(30)
        self.key_one = Ed25519PrivateKey.generate()
        self.key_two = Ed25519PrivateKey.generate()

    def connect(self):
        connection = psycopg.connect(DSN)
        try:
            connection.execute(
                sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema))
            )
            connection.commit()
            return connection
        except BaseException:
            connection.close()
            raise

    def tearDown(self):
        self.db.close()
        self.admin.execute(
            sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema))
        )
        self.admin.close()

    def register_and_activate(self, key_id=KEY_ONE, private_key=None):
        private_key = private_key or self.key_one
        registered = self.catalog.register_public_key(
            key_id, private_key.public_key(), deadline=self.deadline(),
        )
        self.assertEqual(registered["status"], "registered")
        activated = self.catalog.activate_key(key_id, deadline=self.deadline())
        self.assertEqual(activated["status"], "activated")
        return activated

    def sign(self, keyring, *, backup_id=BACKUP_ONE, payload=PAYLOAD_ONE):
        return keyring.sign(
            io.BytesIO(payload), metadata(backup_id),
        )

    def record(self, envelope, *, payload=PAYLOAD_ONE, retained_until=None):
        return self.catalog.record_verified_manifest(
            io.BytesIO(payload),
            envelope,
            retained_until=retained_until or (
                datetime.now(timezone.utc) + timedelta(days=30)
            ),
            deadline=self.deadline(),
        )

    def test_public_key_registration_is_idempotent_and_secret_free(self):
        first = self.catalog.register_public_key(
            KEY_ONE, self.key_one.public_key(), deadline=self.deadline(),
        )
        repeated = self.catalog.register_public_key(
            KEY_ONE, self.key_one.public_key(), deadline=self.deadline(),
        )
        self.assertEqual(first["status"], "registered")
        self.assertEqual(repeated["status"], "unchanged")
        stored = self.db.execute(
            "SELECT key_id, public_key, fingerprint_sha256, status "
            "FROM fuelops_backup_signing_key"
        ).fetchone()
        self.assertEqual(stored[0], KEY_ONE)
        self.assertEqual(
            bytes(stored[1]),
            self.key_one.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            ),
        )
        self.assertEqual(stored[3], "staged")
        self.assertNotIn("private_key", self.catalog.snapshot(deadline=self.deadline()))

    def test_public_key_reuse_and_catalog_capacity_fail_closed(self):
        self.catalog.register_public_key(
            KEY_ONE, self.key_one.public_key(), deadline=self.deadline(),
        )
        with self.assertRaisesRegex(ValueError, "public_key_reused"):
            self.catalog.register_public_key(
                KEY_TWO, self.key_one.public_key(), deadline=self.deadline(),
            )

        bounded = SyntheticBackupSigningKeyCatalog(self.scope, max_keys=1)
        with self.assertRaisesRegex(ValueError, "capacity_reached"):
            bounded.register_public_key(
                KEY_TWO, self.key_two.public_key(), deadline=self.deadline(),
            )

    def test_activation_rotation_preserves_historical_manifest_verification(self):
        self.register_and_activate()
        first_ring = self.catalog.load_keyring(
            self.key_one, deadline=self.deadline(),
        )
        old_envelope = self.sign(first_ring)
        self.record(old_envelope)

        self.catalog.register_public_key(
            KEY_TWO, self.key_two.public_key(), deadline=self.deadline(),
        )
        self.catalog.activate_key(KEY_TWO, deadline=self.deadline())
        second_ring = self.catalog.load_keyring(
            self.key_two, deadline=self.deadline(),
        )
        self.assertEqual(
            second_ring.verify(io.BytesIO(PAYLOAD_ONE), old_envelope)["key_id"],
            KEY_ONE,
        )
        new_envelope = self.sign(
            second_ring, backup_id="backup-catalog-two",
            payload=b"synthetic-fuelops-backup-catalog-two",
        )
        self.assertEqual(new_envelope["key_id"], KEY_TWO)
        self.record(
            new_envelope,
            payload=b"synthetic-fuelops-backup-catalog-two",
        )

        snapshot = self.catalog.snapshot(deadline=self.deadline())
        self.assertEqual(snapshot["active_key_id"], KEY_TWO)
        statuses = {item["key_id"]: item["status"] for item in snapshot["keys"]}
        self.assertEqual(statuses, {KEY_ONE: "verify_only", KEY_TWO: "active"})
        self.assertEqual(snapshot["trusted_key_count"], 2)

    def test_catalog_rejects_tampered_archive_before_recording_reference(self):
        self.register_and_activate()
        ring = self.catalog.load_keyring(self.key_one, deadline=self.deadline())
        envelope = self.sign(ring)
        with self.assertRaisesRegex(
            BackupIntegrityError, "backup_artifact_digest_mismatch",
        ):
            self.record(envelope, payload=PAYLOAD_ONE + b"-tampered")
        count = self.db.execute(
            "SELECT count(*) FROM fuelops_backup_manifest_key_reference"
        ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_verified_manifest_reference_is_idempotent_and_conflicts_are_rejected(self):
        self.register_and_activate()
        ring = self.catalog.load_keyring(self.key_one, deadline=self.deadline())
        envelope = self.sign(ring)
        retention = datetime.now(timezone.utc) + timedelta(days=30)
        first = self.record(envelope, retained_until=retention)
        repeated = self.record(envelope, retained_until=retention)
        self.assertEqual(first["status"], "recorded")
        self.assertEqual(repeated["status"], "unchanged")

        conflicting = self.sign(
            ring, payload=b"different-synthetic-archive",
        )
        with self.assertRaisesRegex(ValueError, "manifest_conflict"):
            self.record(conflicting, payload=b"different-synthetic-archive")
        events = self.db.execute(
            "SELECT action, revision "
            "FROM fuelops_backup_manifest_key_reference_event ORDER BY event_id"
        ).fetchall()
        self.assertEqual(events, [("recorded", 1)])

    def test_key_retirement_waits_for_authorized_archive_absence(self):
        self.register_and_activate()
        ring_one = self.catalog.load_keyring(self.key_one, deadline=self.deadline())
        envelope = self.sign(ring_one)
        self.record(envelope)

        self.catalog.register_public_key(
            KEY_TWO, self.key_two.public_key(), deadline=self.deadline(),
        )
        self.catalog.activate_key(KEY_TWO, deadline=self.deadline())
        with self.assertRaisesRegex(
            BackupIntegrityError, "backup_key_catalog_references_retained",
        ):
            self.catalog.retire_key(KEY_ONE, deadline=self.deadline())

        denied = lambda _snapshot: {
            "authorized": False, "reason_code": "archive_absent",
        }
        with self.assertRaisesRegex(
            BackupIntegrityError, "backup_key_catalog_release_not_authorized",
        ):
            self.catalog.release_manifest_reference(
                BACKUP_ONE, authorize_release=denied, deadline=self.deadline(),
            )

        released = self.catalog.release_manifest_reference(
            BACKUP_ONE,
            authorize_release=lambda _snapshot: {
                "authorized": True, "reason_code": "archive_absent",
            },
            deadline=self.deadline(),
        )
        self.assertEqual(released["status"], "released")
        retired = self.catalog.retire_key(KEY_ONE, deadline=self.deadline())
        self.assertEqual(retired["status"], "retired")
        self.assertNotIn(KEY_ONE, self.catalog.verification_keys(deadline=self.deadline()))
        events = self.db.execute(
            "SELECT action, from_status, to_status, reason_code "
            "FROM fuelops_backup_signing_key_event "
            "WHERE key_id = %s ORDER BY revision",
            (KEY_ONE,),
        ).fetchall()
        self.assertEqual(
            events,
            [
                ("registered", None, "staged", None),
                ("activated", "staged", "active", None),
                ("demoted", "active", "verify_only", None),
                ("retired", "verify_only", "revoked", "retired"),
            ],
        )

    def test_compromised_key_revocation_is_authorized_and_keeps_reference_audit(self):
        self.register_and_activate()
        ring = self.catalog.load_keyring(self.key_one, deadline=self.deadline())
        self.record(self.sign(ring))
        denied = lambda _snapshot: {
            "authorized": False, "reason_code": "key_compromised",
        }
        with self.assertRaisesRegex(
            BackupIntegrityError, "backup_key_catalog_compromise_not_authorized",
        ):
            self.catalog.revoke_compromised_key(
                KEY_ONE, authorize_compromise=denied, deadline=self.deadline(),
            )

        revoked = self.catalog.revoke_compromised_key(
            KEY_ONE,
            authorize_compromise=lambda _snapshot: {
                "authorized": True, "reason_code": "key_compromised",
            },
            deadline=self.deadline(),
        )
        self.assertEqual(revoked["status"], "compromised")
        snapshot = self.catalog.snapshot(deadline=self.deadline())
        self.assertIsNone(snapshot["active_key_id"])
        self.assertEqual(snapshot["keys"][0]["retained_manifest_count"], 1)
        self.assertNotIn(KEY_ONE, self.catalog.verification_keys(deadline=self.deadline()))

    def test_keyring_load_rejects_a_mismatched_private_signer(self):
        self.register_and_activate()
        with self.assertRaisesRegex(
            BackupIntegrityError, "backup_key_catalog_signer_mismatch",
        ):
            self.catalog.load_keyring(self.key_two, deadline=self.deadline())

    def test_key_and_manifest_reference_audit_rows_are_append_only(self):
        self.register_and_activate()
        ring = self.catalog.load_keyring(self.key_one, deadline=self.deadline())
        self.record(self.sign(ring))

        operations = (
            "UPDATE fuelops_backup_signing_key_event SET reason_code = 'retired'",
            "DELETE FROM fuelops_backup_signing_key_event",
            "DELETE FROM fuelops_backup_signing_key",
            "UPDATE fuelops_backup_manifest_key_reference "
            "SET manifest_sha256 = repeat('0', 64)",
            "DELETE FROM fuelops_backup_manifest_key_reference",
            "UPDATE fuelops_backup_manifest_key_reference_event "
            "SET reason_code = 'archive_absent'",
            "DELETE FROM fuelops_backup_manifest_key_reference_event",
        )
        for statement in operations:
            with self.subTest(statement=statement), self.assertRaises(Exception):
                self.db.execute(statement)
            self.db.rollback()


if __name__ == "__main__":
    unittest.main()
