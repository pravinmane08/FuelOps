"""Synthetic in-memory archive adapter for signed FuelOps backup manifests.

This adapter deliberately has no filesystem, network, encryption, deletion or
cloud-provider integration. It exercises the archive put/retrieve boundary
against the durable public-key catalog using bounded synthetic bytes only.
"""
import hashlib
import io
import json
import re
import threading

from postgres.backup_integrity import (
    BackupIntegrityError,
    verify_signed_backup_manifest,
)


_BACKUP_ID = re.compile(r"backup-[a-z0-9][a-z0-9-]{0,47}")
_READ_CHUNK_BYTES = 1024 * 1024
_DEFAULT_MAX_ARTIFACT_BYTES = 32 * 1024 * 1024
_MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
_DEFAULT_MAX_TOTAL_BYTES = 64 * 1024 * 1024
_MAX_TOTAL_BYTES = 256 * 1024 * 1024
_DEFAULT_MAX_OBJECTS = 128
_MAX_OBJECTS = 128
_MAX_ENVELOPE_BYTES = 16 * 1024


def _validate_backup_id(value):
    if not isinstance(value, str) or not _BACKUP_ID.fullmatch(value):
        raise ValueError("backup_archive_id_invalid")
    return value


def _encode_envelope(envelope):
    if type(envelope) is not dict:
        raise ValueError("backup_archive_manifest_invalid")
    try:
        encoded = json.dumps(
            envelope,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("ascii")
    except (TypeError, ValueError, UnicodeError):
        raise ValueError("backup_archive_manifest_invalid") from None
    if len(encoded) > _MAX_ENVELOPE_BYTES:
        raise ValueError("backup_archive_manifest_size_limit_exceeded")
    return encoded


class SyntheticBackupArchiveStore:
    """Bounded, immutable in-memory archive store backed by the key catalog.

    The put_archive method asks the catalog to verify the actual bytes and
    persist the signed-manifest/key reference before making the object visible.
    Retrieval obtains current trusted public keys and re-verifies both
    signature and archive bytes. This is a synthetic contract, not durable
    storage.
    """

    def __init__(
        self,
        catalog,
        *,
        max_artifact_bytes=_DEFAULT_MAX_ARTIFACT_BYTES,
        max_total_bytes=_DEFAULT_MAX_TOTAL_BYTES,
        max_objects=_DEFAULT_MAX_OBJECTS,
    ):
        if not callable(getattr(catalog, "record_verified_manifest", None)):
            raise ValueError("backup_archive_catalog_record_required")
        if not callable(getattr(catalog, "verification_keys", None)):
            raise ValueError("backup_archive_catalog_keys_required")
        if (
            type(max_artifact_bytes) is not int
            or not 1 <= max_artifact_bytes <= _MAX_ARTIFACT_BYTES
        ):
            raise ValueError("backup_archive_size_limit_invalid")
        if (
            type(max_total_bytes) is not int
            or not max_artifact_bytes <= max_total_bytes <= _MAX_TOTAL_BYTES
        ):
            raise ValueError("backup_archive_total_size_limit_invalid")
        if type(max_objects) is not int or not 1 <= max_objects <= _MAX_OBJECTS:
            raise ValueError("backup_archive_object_limit_invalid")

        self.catalog = catalog
        self.max_artifact_bytes = max_artifact_bytes
        self.max_total_bytes = max_total_bytes
        self.max_objects = max_objects
        self._total_bytes = 0
        self._reserved_bytes = 0
        self._staging = threading.BoundedSemaphore(1)
        self._lock = threading.RLock()
        self._objects = {}

    def _read_bounded(self, artifact_stream):
        reader = getattr(artifact_stream, "read", None)
        if not callable(reader):
            raise ValueError("backup_archive_stream_invalid")

        # Keep one mutable staging buffer. A list of chunks followed by join()
        # temporarily retains both the chunks and a second full-size payload,
        # exceeding the reservation's one-artifact memory budget.
        payload = bytearray()
        size = 0
        try:
            while True:
                read_size = min(
                    _READ_CHUNK_BYTES,
                    self.max_artifact_bytes - size + 1,
                )
                chunk = reader(read_size)
                if type(chunk) is not bytes:
                    raise BackupIntegrityError("backup_archive_read_failed")
                if not chunk:
                    break
                if len(chunk) > self.max_artifact_bytes - size:
                    raise BackupIntegrityError("backup_archive_size_limit_exceeded")
                payload.extend(chunk)
                size += len(chunk)
        except BackupIntegrityError:
            raise
        except Exception:
            raise BackupIntegrityError("backup_archive_read_failed") from None

        if size == 0:
            raise BackupIntegrityError("backup_archive_empty")
        return payload

    @staticmethod
    def _validate_catalog_reference(reference, *, backup_id, key_id, digest):
        if (
            type(reference) is not dict
            or reference.get("backup_id") != backup_id
            or reference.get("key_id") != key_id
            or reference.get("artifact_sha256") != digest
            or reference.get("status") not in ("recorded", "unchanged")
        ):
            raise BackupIntegrityError("backup_archive_catalog_reference_invalid")

    def put_archive(
        self,
        artifact_stream,
        envelope,
        *,
        retained_until,
        deadline,
    ):
        """Verify and store one immutable synthetic archive; reserve memory first."""
        # Serialize staging and reserve the maximum possible object footprint
        # before reading caller-controlled bytes. This bounds stored + in-flight
        # payload memory even when multiple writers arrive concurrently.
        if not self._staging.acquire(blocking=False):
            raise ValueError("backup_archive_staging_capacity_reached")
        reserved = self.max_artifact_bytes
        reservation_acquired = False
        converted = False
        try:
            with self._lock:
                if (
                    reserved
                    > self.max_total_bytes - self._total_bytes - self._reserved_bytes
                ):
                    raise ValueError("backup_archive_total_capacity_reached")
                self._reserved_bytes += reserved
                reservation_acquired = True

            payload = self._read_bounded(artifact_stream)
            envelope_bytes = _encode_envelope(envelope)
            normalized_envelope = json.loads(envelope_bytes.decode("ascii"))
            manifest = normalized_envelope.get("manifest")
            if type(manifest) is not dict:
                raise ValueError("backup_archive_manifest_invalid")

            backup_id = _validate_backup_id(manifest.get("backup_id"))
            key_id = normalized_envelope.get("key_id")
            if not isinstance(key_id, str):
                raise ValueError("backup_archive_signing_key_id_invalid")
            digest = hashlib.sha256(payload).hexdigest()

            with self._lock:
                existing = self._objects.get(backup_id)
                if existing is not None:
                    if (
                        existing["artifact"] != payload
                        or existing["envelope"] != envelope_bytes
                    ):
                        raise ValueError("backup_archive_immutable_conflict")
                elif len(self._objects) >= self.max_objects:
                    raise ValueError("backup_archive_capacity_reached")

                reference = self.catalog.record_verified_manifest(
                    io.BytesIO(payload),
                    normalized_envelope,
                    retained_until=retained_until,
                    deadline=deadline,
                )
                self._validate_catalog_reference(
                    reference,
                    backup_id=backup_id,
                    key_id=key_id,
                    digest=digest,
                )

                if existing is not None:
                    return self._snapshot(backup_id, existing, status="unchanged")

                record = {
                    "artifact": payload,
                    "envelope": envelope_bytes,
                    "sha256": digest,
                    "size_bytes": len(payload),
                    "key_id": key_id,
                }
                self._objects[backup_id] = record
                self._total_bytes += len(payload)
                self._reserved_bytes -= reserved
                converted = True
                return self._snapshot(backup_id, record, status="stored")
        finally:
            if reservation_acquired and not converted:
                with self._lock:
                    self._reserved_bytes -= reserved
            self._staging.release()

    def get_archive(self, backup_id, *, deadline):
        """Retrieve bytes only after current catalog trust and archive checks pass."""
        backup_id = _validate_backup_id(backup_id)
        with self._lock:
            record = self._objects.get(backup_id)
            if record is None:
                raise BackupIntegrityError("backup_archive_not_found")
            payload = record["artifact"]
            envelope_bytes = record["envelope"]

        try:
            envelope = json.loads(envelope_bytes.decode("ascii"))
        except (UnicodeError, ValueError):
            raise BackupIntegrityError("backup_archive_manifest_corrupt") from None

        trusted_keys = self.catalog.verification_keys(deadline=deadline)
        try:
            verified = verify_signed_backup_manifest(
                io.BytesIO(payload),
                envelope,
                trusted_public_keys=trusted_keys,
                max_artifact_bytes=self.max_artifact_bytes,
            )
        except BackupIntegrityError:
            raise
        except ValueError:
            raise BackupIntegrityError("backup_archive_manifest_invalid") from None
        manifest = verified["manifest"]
        if manifest["backup_id"] != backup_id:
            raise BackupIntegrityError("backup_archive_identity_mismatch")

        return {
            "status": "verified",
            "backup_id": backup_id,
            "key_id": verified["key_id"],
            "sha256": manifest["sha256"],
            "size_bytes": manifest["size_bytes"],
            "manifest": dict(manifest),
            "artifact_bytes": payload,
        }

    def has_archive(self, backup_id):
        """Return only whether an opaque synthetic archive ID is present."""
        backup_id = _validate_backup_id(backup_id)
        with self._lock:
            return backup_id in self._objects

    def inventory_snapshot(self):
        """Return metadata-only inventory; archive bytes and signatures stay private."""
        with self._lock:
            return tuple(
                {
                    "backup_id": backup_id,
                    "key_id": record["key_id"],
                    "sha256": record["sha256"],
                    "size_bytes": record["size_bytes"],
                }
                for backup_id, record in sorted(self._objects.items())
            )

    @staticmethod
    def _snapshot(backup_id, record, *, status):
        return {
            "status": status,
            "backup_id": backup_id,
            "key_id": record["key_id"],
            "sha256": record["sha256"],
            "size_bytes": record["size_bytes"],
        }
