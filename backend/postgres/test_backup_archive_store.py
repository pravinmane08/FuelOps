"""Synthetic archive storage and retrieval contracts for signed backups."""
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import base64
import hashlib
import io
import os
import threading
import unittest
import uuid

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None

from postgres.backup_archive_store import SyntheticBackupArchiveStore
from postgres.backup_integrity import (
    BackupIntegrityError,
    create_signed_backup_manifest,
    verify_signed_backup_manifest,
)
from postgres.backup_key_catalog import SyntheticBackupSigningKeyCatalog
from postgres.migrate import apply_migrations
from postgres.request_deadline import RequestDeadline


DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)
KEY_ONE = "signing-key-archive-one"
KEY_TWO = "signing-key-archive-two"
BACKUP_ONE = "backup-archive-one"
BACKUP_TWO = "backup-archive-two"
PAYLOAD_ONE = b"synthetic-fuelops-archive-one"
PAYLOAD_TWO = b"synthetic-fuelops-archive-two"
RETAINED_UNTIL = datetime(2027, 1, 2, 0, 0, tzinfo=timezone.utc)


def metadata(backup_id):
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


class MemoryCatalog:
    """Driver-independent fake of the exact catalog methods used by the store."""

    def __init__(self, public_keys):
        self.keys = dict(public_keys)
        self.references = {}
        self.calls = 0
        self.lock = threading.Lock()

    def record_verified_manifest(
        self, artifact_stream, envelope, *, retained_until, deadline,
    ):
        verified = verify_signed_backup_manifest(
            artifact_stream,
            envelope,
            trusted_public_keys=self.keys,
        )
        manifest = verified["manifest"]
        backup_id = manifest["backup_id"]
        key_id = verified["key_id"]
        digest = manifest["sha256"]
        manifest_digest = hashlib.sha256(
            __import__("json").dumps(
                envelope, sort_keys=True, separators=(",", ":"),
            ).encode("ascii")
        ).hexdigest()
        identity = (key_id, manifest_digest, digest, retained_until)
        with self.lock:
            self.calls += 1
            existing = self.references.get(backup_id)
            if existing is not None:
                if existing != identity:
                    raise ValueError("backup_key_catalog_manifest_conflict")
                status = "unchanged"
            else:
                self.references[backup_id] = identity
                status = "recorded"
        return {
            "status": status,
            "backup_id": backup_id,
            "key_id": key_id,
            "artifact_sha256": digest,
        }

    def verification_keys(self, *, deadline):
        return dict(self.keys)


class BackupArchiveStoreTests(unittest.TestCase):
    def setUp(self):
        self.private_key = Ed25519PrivateKey.generate()
        self.key_id = KEY_ONE
        self.catalog = MemoryCatalog({self.key_id: self.private_key.public_key()})
        self.store = SyntheticBackupArchiveStore(self.catalog)
        self.deadline = object()

    def sign(self, payload=PAYLOAD_ONE, backup_id=BACKUP_ONE):
        return create_signed_backup_manifest(
            io.BytesIO(payload),
            metadata(backup_id),
            signing_key=self.private_key,
            signing_key_id=self.key_id,
        )

    def put(self, payload=PAYLOAD_ONE, backup_id=BACKUP_ONE, envelope=None):
        envelope = envelope or self.sign(payload, backup_id)
        return self.store.put_archive(
            io.BytesIO(payload),
            envelope,
            retained_until=RETAINED_UNTIL,
            deadline=self.deadline,
        )

    def test_put_and_retrieve_reverify_signature_and_actual_archive_bytes(self):
        envelope = self.sign()
        stored = self.put(envelope=envelope)
        restored = self.store.get_archive(BACKUP_ONE, deadline=self.deadline)

        self.assertEqual(stored["status"], "stored")
        self.assertEqual(restored["status"], "verified")
        self.assertEqual(restored["artifact_bytes"], PAYLOAD_ONE)
        self.assertEqual(restored["key_id"], KEY_ONE)
        self.assertEqual(restored["sha256"], hashlib.sha256(PAYLOAD_ONE).hexdigest())
        self.assertEqual(restored["manifest"]["backup_id"], BACKUP_ONE)
        self.assertEqual(self.catalog.references[BACKUP_ONE][0], KEY_ONE)

    def test_exact_replay_is_idempotent_and_conflicting_replay_is_rejected(self):
        envelope = self.sign()
        self.assertEqual(self.put(envelope=envelope)["status"], "stored")
        replay = self.put(envelope=envelope)
        self.assertEqual(replay["status"], "unchanged")
        self.assertEqual(self.catalog.calls, 2)

        conflicting = self.sign(PAYLOAD_TWO, BACKUP_ONE)
        with self.assertRaisesRegex(ValueError, "immutable_conflict"):
            self.put(PAYLOAD_TWO, BACKUP_ONE, conflicting)
        self.assertEqual(self.store.get_archive(
            BACKUP_ONE, deadline=self.deadline,
        )["artifact_bytes"], PAYLOAD_ONE)

    def test_invalid_signature_never_creates_object_or_catalog_reference(self):
        envelope = self.sign()
        envelope["signature"] = base64.b64encode(bytes(64)).decode("ascii")
        with self.assertRaises(BackupIntegrityError):
            self.put(envelope=envelope)
        self.assertFalse(self.store.has_archive(BACKUP_ONE))
        self.assertEqual(self.catalog.references, {})

    def test_tampered_stored_archive_is_rejected_on_retrieval(self):
        self.put()
        self.store._objects[BACKUP_ONE]["artifact"] = b"tampered-synthetic-bytes"
        with self.assertRaisesRegex(BackupIntegrityError, "digest_mismatch"):
            self.store.get_archive(BACKUP_ONE, deadline=self.deadline)

    def test_revoked_or_removed_signing_key_blocks_retrieval(self):
        self.put()
        self.catalog.keys.clear()
        with self.assertRaisesRegex(BackupIntegrityError, "signing_key_untrusted"):
            self.store.get_archive(BACKUP_ONE, deadline=self.deadline)

    def test_inventory_is_metadata_only_and_returns_fresh_snapshots(self):
        self.put()
        snapshot = self.store.inventory_snapshot()
        self.assertEqual(len(snapshot), 1)
        self.assertEqual(
            set(snapshot[0]),
            {"backup_id", "key_id", "sha256", "size_bytes"},
        )
        self.assertNotIn("artifact_bytes", snapshot[0])
        self.assertNotIn("signature", snapshot[0])
        snapshot[0]["backup_id"] = "changed"
        self.assertTrue(self.store.has_archive(BACKUP_ONE))
        self.assertEqual(self.store.inventory_snapshot()[0]["backup_id"], BACKUP_ONE)

    def test_bounded_reader_uses_one_mutable_staging_buffer(self):
        payload = self.store._read_bounded(io.BytesIO(PAYLOAD_ONE))
        self.assertIsInstance(payload, bytearray)
        self.assertEqual(payload, PAYLOAD_ONE)

    def test_stream_is_not_closed_and_non_binary_reads_fail_closed(self):
        stream = io.BytesIO(PAYLOAD_ONE)
        self.store.put_archive(
            stream,
            self.sign(),
            retained_until=RETAINED_UNTIL,
            deadline=self.deadline,
        )
        self.assertFalse(stream.closed)

        class BytearrayStream:
            def read(self, _size):
                return bytearray(b"not-bytes")

        with self.assertRaisesRegex(BackupIntegrityError, "read_failed"):
            self.store.put_archive(
                BytearrayStream(),
                self.sign(PAYLOAD_TWO, BACKUP_TWO),
                retained_until=RETAINED_UNTIL,
                deadline=self.deadline,
            )

    def test_empty_and_oversized_archives_are_rejected_before_catalog_write(self):
        with self.assertRaisesRegex(BackupIntegrityError, "empty"):
            SyntheticBackupArchiveStore(self.catalog).put_archive(
                io.BytesIO(b""),
                self.sign(b"x"),
                retained_until=RETAINED_UNTIL,
                deadline=self.deadline,
            )

        bounded = SyntheticBackupArchiveStore(
            self.catalog, max_artifact_bytes=4,
        )
        with self.assertRaisesRegex(BackupIntegrityError, "size_limit_exceeded"):
            bounded.put_archive(
                io.BytesIO(b"12345"),
                self.sign(b"12345", BACKUP_TWO),
                retained_until=RETAINED_UNTIL,
                deadline=self.deadline,
            )
        self.assertEqual(self.catalog.references, {})

    def test_object_capacity_is_enforced_before_catalog_reference_creation(self):
        bounded = SyntheticBackupArchiveStore(self.catalog, max_objects=1)
        bounded.put_archive(
            io.BytesIO(PAYLOAD_ONE),
            self.sign(),
            retained_until=RETAINED_UNTIL,
            deadline=self.deadline,
        )
        with self.assertRaisesRegex(ValueError, "capacity_reached"):
            bounded.put_archive(
                io.BytesIO(PAYLOAD_TWO),
                self.sign(PAYLOAD_TWO, BACKUP_TWO),
                retained_until=RETAINED_UNTIL,
                deadline=self.deadline,
            )
        self.assertNotIn(BACKUP_TWO, self.catalog.references)

    def test_total_byte_capacity_is_enforced_before_catalog_reference_creation(self):
        bounded = SyntheticBackupArchiveStore(
            self.catalog, max_artifact_bytes=5, max_total_bytes=5,
        )
        first = create_signed_backup_manifest(
            io.BytesIO(b"12345"),
            metadata(BACKUP_ONE),
            signing_key=self.private_key,
            signing_key_id=self.key_id,
        )
        bounded.put_archive(
            io.BytesIO(b"12345"),
            first,
            retained_until=RETAINED_UNTIL,
            deadline=self.deadline,
        )
        second = create_signed_backup_manifest(
            io.BytesIO(b"x"),
            metadata(BACKUP_TWO),
            signing_key=self.private_key,
            signing_key_id=self.key_id,
        )
        with self.assertRaisesRegex(ValueError, "total_capacity_reached"):
            bounded.put_archive(
                io.BytesIO(b"x"),
                second,
                retained_until=RETAINED_UNTIL,
                deadline=self.deadline,
            )
        self.assertNotIn(BACKUP_TWO, self.catalog.references)

    def test_concurrent_exact_replays_create_one_immutable_object(self):
        envelope = self.sign()

        def write_one(_index):
            return self.store.put_archive(
                io.BytesIO(PAYLOAD_ONE),
                envelope,
                retained_until=RETAINED_UNTIL,
                deadline=self.deadline,
            )["status"]

        with ThreadPoolExecutor(max_workers=8) as executor:
            statuses = list(executor.map(write_one, range(8)))
        self.assertEqual(statuses.count("stored"), 1)
        self.assertEqual(statuses.count("unchanged"), 7)
        self.assertEqual(len(self.store.inventory_snapshot()), 1)

    def test_inflight_upload_reserves_capacity_and_serializes_staging(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockingStream:
            def __init__(self, payload):
                self.payload = payload
                self.done = False

            def read(self, _size):
                if not self.done:
                    entered.set()
                    release.wait(timeout=2)
                    self.done = True
                    return self.payload
                return b""

        envelope = self.sign()
        errors = []

        def first_upload():
            try:
                self.store.put_archive(
                    BlockingStream(PAYLOAD_ONE),
                    envelope,
                    retained_until=RETAINED_UNTIL,
                    deadline=self.deadline,
                )
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=first_upload)
        worker.start()
        self.assertTrue(entered.wait(timeout=2))
        self.assertEqual(
            self.store._reserved_bytes, self.store.max_artifact_bytes,
        )
        with self.assertRaisesRegex(ValueError, "staging_capacity_reached"):
            self.store.put_archive(
                io.BytesIO(PAYLOAD_TWO),
                self.sign(PAYLOAD_TWO, BACKUP_TWO),
                retained_until=RETAINED_UNTIL,
                deadline=self.deadline,
            )
        release.set()
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.store._reserved_bytes, 0)
        self.assertEqual(self.store._total_bytes, len(PAYLOAD_ONE))

    def test_invalid_id_and_missing_archive_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "id_invalid"):
            self.store.get_archive("../backup", deadline=self.deadline)
        with self.assertRaisesRegex(BackupIntegrityError, "not_found"):
            self.store.get_archive(BACKUP_ONE, deadline=self.deadline)


@unittest.skipUnless(
    ENABLED,
    "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database",
)
class PostgresBackupArchiveStoreTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_backup_store_" + uuid.uuid4().hex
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

        self.catalog = SyntheticBackupSigningKeyCatalog(scope)
        self.store = SyntheticBackupArchiveStore(self.catalog)
        self.deadline = lambda: RequestDeadline(30)
        self.key_one = Ed25519PrivateKey.generate()
        self.key_two = Ed25519PrivateKey.generate()
        self.catalog.register_public_key(
            KEY_ONE, self.key_one.public_key(), deadline=self.deadline(),
        )
        self.catalog.activate_key(KEY_ONE, deadline=self.deadline())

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

    def test_archive_retrieval_remains_valid_after_signing_key_rotation(self):
        first_keyring = self.catalog.load_keyring(
            self.key_one, deadline=self.deadline(),
        )
        first_envelope = first_keyring.sign(
            io.BytesIO(PAYLOAD_ONE), metadata(BACKUP_ONE),
        )
        stored = self.store.put_archive(
            io.BytesIO(PAYLOAD_ONE),
            first_envelope,
            retained_until=datetime.now(timezone.utc) + timedelta(days=30),
            deadline=self.deadline(),
        )
        self.assertEqual(stored["status"], "stored")

        self.catalog.register_public_key(
            KEY_TWO, self.key_two.public_key(), deadline=self.deadline(),
        )
        self.catalog.activate_key(KEY_TWO, deadline=self.deadline())

        historical = self.store.get_archive(
            BACKUP_ONE, deadline=self.deadline(),
        )
        self.assertEqual(historical["status"], "verified")
        self.assertEqual(historical["key_id"], KEY_ONE)
        self.assertEqual(historical["artifact_bytes"], PAYLOAD_ONE)

        second_keyring = self.catalog.load_keyring(
            self.key_two, deadline=self.deadline(),
        )
        second_envelope = second_keyring.sign(
            io.BytesIO(PAYLOAD_TWO), metadata(BACKUP_TWO),
        )
        self.store.put_archive(
            io.BytesIO(PAYLOAD_TWO),
            second_envelope,
            retained_until=datetime.now(timezone.utc) + timedelta(days=30),
            deadline=self.deadline(),
        )
        current = self.store.get_archive(
            BACKUP_TWO, deadline=self.deadline(),
        )
        self.assertEqual(current["key_id"], KEY_TWO)
        self.assertEqual(current["artifact_bytes"], PAYLOAD_TWO)
