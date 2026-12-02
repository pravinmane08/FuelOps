"""Streaming archive integrity and signed synthetic backup manifests.

This module is a provider-neutral verification boundary. It reads an already
opened binary stream, computes the archive digest without buffering the whole
artifact, and signs/verifies a canonical metadata envelope with caller-owned
Ed25519 keys. It does not open storage, persist keys, contact a KMS, or delete
or restore backup artifacts.
"""
import base64
import binascii
from datetime import datetime, timezone
import hashlib
import json
import re

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)


_MANIFEST_VERSION = "fuelops-backup-manifest-v1"
_SIGNATURE_ALGORITHM = "Ed25519"
_READ_CHUNK_BYTES = 1024 * 1024
_MAX_ARTIFACT_BYTES = 2**63 - 1
_MAX_MANIFEST_BYTES = 16 * 1024
_MAX_RESTORE_SECONDS = 7 * 24 * 60 * 60
_ID = re.compile(r"backup-[a-z0-9][a-z0-9-]{0,47}\Z")
_REGION = re.compile(r"[a-z][a-z0-9-]{0,31}\Z")
_FAILURE_DOMAIN = re.compile(r"[a-z][a-z0-9-]{0,47}\Z")
_KEY_REF = re.compile(r"key-[a-z0-9][a-z0-9-]{0,47}\Z")
_SIGNING_KEY_ID = re.compile(r"signing-key-[a-z0-9][a-z0-9-]{0,47}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")
_METADATA_FIELDS = frozenset({
    "backup_id", "created_at", "recovery_point_at", "region",
    "failure_domain", "encrypted", "key_ref", "wal_contiguous",
    "restore_verified_at", "restore_duration_seconds",
})
_MANIFEST_FIELDS = _METADATA_FIELDS | frozenset({"sha256", "size_bytes"})
_ENVELOPE_FIELDS = frozenset({"version", "algorithm", "key_id", "manifest", "signature"})


class BackupIntegrityError(RuntimeError):
    """Fixed-code backup verification failure without artifact/key details."""


def _utc_timestamp(value, code):
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value):
        raise ValueError(code)
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc,
        )
    except ValueError:
        raise ValueError(code) from None


def _validate_metadata(metadata):
    if type(metadata) is not dict or set(metadata) != _METADATA_FIELDS:
        raise ValueError("backup_manifest_metadata_shape_invalid")

    backup_id = metadata["backup_id"]
    if not isinstance(backup_id, str) or not _ID.fullmatch(backup_id):
        raise ValueError("backup_manifest_id_invalid")
    created = _utc_timestamp(
        metadata["created_at"], "backup_manifest_created_at_invalid",
    )
    recovery = _utc_timestamp(
        metadata["recovery_point_at"], "backup_manifest_recovery_point_invalid",
    )
    if recovery > created:
        raise ValueError("backup_manifest_timestamp_order_invalid")

    region = metadata["region"]
    if not isinstance(region, str) or not _REGION.fullmatch(region):
        raise ValueError("backup_manifest_region_invalid")
    failure_domain = metadata["failure_domain"]
    if (
        not isinstance(failure_domain, str)
        or not _FAILURE_DOMAIN.fullmatch(failure_domain)
    ):
        raise ValueError("backup_manifest_failure_domain_invalid")

    if type(metadata["encrypted"]) is not bool:
        raise ValueError("backup_manifest_encryption_flag_invalid")
    key_ref = metadata["key_ref"]
    if not isinstance(key_ref, str) or not _KEY_REF.fullmatch(key_ref):
        raise ValueError("backup_manifest_key_reference_invalid")
    if type(metadata["wal_contiguous"]) is not bool:
        raise ValueError("backup_manifest_wal_flag_invalid")

    verified_raw = metadata["restore_verified_at"]
    duration_raw = metadata["restore_duration_seconds"]
    if verified_raw is None and duration_raw is None:
        pass
    elif verified_raw is None or duration_raw is None:
        raise ValueError("backup_manifest_restore_pair_invalid")
    else:
        verified = _utc_timestamp(
            verified_raw, "backup_manifest_restore_time_invalid",
        )
        if verified < created:
            raise ValueError("backup_manifest_restore_time_order_invalid")
        if (
            type(duration_raw) is not int
            or not 0 <= duration_raw <= _MAX_RESTORE_SECONDS
        ):
            raise ValueError("backup_manifest_restore_duration_invalid")

    return {key: metadata[key] for key in sorted(_METADATA_FIELDS)}


def _bounded_artifact_limit(value):
    if type(value) is not int or not 1 <= value <= _MAX_ARTIFACT_BYTES:
        raise ValueError("backup_artifact_size_limit_invalid")
    return value


def _hash_stream(artifact_stream, max_artifact_bytes):
    reader = getattr(artifact_stream, "read", None)
    if not callable(reader):
        raise ValueError("backup_artifact_stream_invalid")

    digest = hashlib.sha256()
    size = 0
    try:
        while True:
            chunk = reader(_READ_CHUNK_BYTES)
            if type(chunk) is not bytes:
                raise BackupIntegrityError("backup_artifact_read_failed")
            if not chunk:
                break
            if len(chunk) > max_artifact_bytes - size:
                raise BackupIntegrityError("backup_artifact_size_limit_exceeded")
            size += len(chunk)
            digest.update(chunk)
    except BackupIntegrityError:
        raise
    except Exception:
        raise BackupIntegrityError("backup_artifact_read_failed") from None

    if size == 0:
        raise BackupIntegrityError("backup_artifact_empty")
    return digest.hexdigest(), size


def _canonical_payload(key_id, manifest):
    payload = {
        "version": _MANIFEST_VERSION,
        "algorithm": _SIGNATURE_ALGORITHM,
        "key_id": key_id,
        "manifest": manifest,
    }
    try:
        encoded = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("ascii")
    except (TypeError, ValueError, UnicodeError):
        raise ValueError("backup_manifest_encoding_invalid") from None
    if len(encoded) > _MAX_MANIFEST_BYTES:
        raise ValueError("backup_manifest_size_limit_exceeded")
    return encoded


def _validate_manifest(manifest):
    if type(manifest) is not dict or set(manifest) != _MANIFEST_FIELDS:
        raise ValueError("backup_manifest_shape_invalid")
    metadata = {key: manifest[key] for key in _METADATA_FIELDS}
    normalized = _validate_metadata(metadata)

    digest = manifest["sha256"]
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        raise ValueError("backup_manifest_digest_invalid")
    size = manifest["size_bytes"]
    if type(size) is not int or not 1 <= size <= _MAX_ARTIFACT_BYTES:
        raise ValueError("backup_manifest_size_invalid")

    normalized["sha256"] = digest
    normalized["size_bytes"] = size
    return normalized


def _validate_key_id(value):
    if not isinstance(value, str) or not _SIGNING_KEY_ID.fullmatch(value):
        raise ValueError("backup_manifest_signing_key_id_invalid")
    return value


def create_signed_backup_manifest(
    artifact_stream,
    metadata,
    *,
    signing_key,
    signing_key_id,
    max_artifact_bytes=_MAX_ARTIFACT_BYTES,
):
    """Hash an open binary stream and return a canonical Ed25519-signed envelope.

    The stream is consumed from its current position but is not closed. The
    caller supplies the signing key and owns its storage/rotation. Only the
    public manifest, key identifier and detached signature are returned.
    """
    if not isinstance(signing_key, Ed25519PrivateKey):
        raise ValueError("backup_manifest_signing_key_invalid")
    key_id = _validate_key_id(signing_key_id)
    limit = _bounded_artifact_limit(max_artifact_bytes)
    normalized = _validate_metadata(metadata)
    digest, size = _hash_stream(artifact_stream, limit)
    manifest = dict(normalized)
    manifest["sha256"] = digest
    manifest["size_bytes"] = size
    manifest = _validate_manifest(manifest)
    signature = signing_key.sign(_canonical_payload(key_id, manifest))
    return {
        "version": _MANIFEST_VERSION,
        "algorithm": _SIGNATURE_ALGORITHM,
        "key_id": key_id,
        "manifest": manifest,
        "signature": base64.b64encode(signature).decode("ascii"),
    }


def verify_signed_backup_manifest(
    artifact_stream,
    envelope,
    *,
    trusted_public_keys,
    max_artifact_bytes=_MAX_ARTIFACT_BYTES,
):
    """Verify the envelope signature and the actual streamed archive bytes.

    trusted_public_keys is a caller-owned mapping from opaque key IDs to
    Ed25519 public-key objects. The function does not fetch keys or infer trust
    from manifest metadata. It returns the validated manifest only after both
    signature and byte digest/size checks succeed.
    """
    if type(envelope) is not dict or set(envelope) != _ENVELOPE_FIELDS:
        raise ValueError("backup_manifest_envelope_shape_invalid")
    if envelope["version"] != _MANIFEST_VERSION:
        raise ValueError("backup_manifest_version_unsupported")
    if envelope["algorithm"] != _SIGNATURE_ALGORITHM:
        raise ValueError("backup_manifest_algorithm_unsupported")
    key_id = _validate_key_id(envelope["key_id"])
    if type(trusted_public_keys) is not dict:
        raise ValueError("backup_manifest_trust_store_invalid")
    public_key = trusted_public_keys.get(key_id)
    if not isinstance(public_key, Ed25519PublicKey):
        raise BackupIntegrityError("backup_manifest_signing_key_untrusted")

    manifest = _validate_manifest(envelope["manifest"])
    signature_text = envelope["signature"]
    if not isinstance(signature_text, str):
        raise ValueError("backup_manifest_signature_invalid")
    try:
        signature = base64.b64decode(signature_text, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("backup_manifest_signature_invalid") from None
    if len(signature) != 64:
        raise ValueError("backup_manifest_signature_invalid")

    try:
        public_key.verify(signature, _canonical_payload(key_id, manifest))
    except InvalidSignature:
        raise BackupIntegrityError("backup_manifest_signature_invalid") from None

    limit = _bounded_artifact_limit(max_artifact_bytes)
    actual_digest, actual_size = _hash_stream(artifact_stream, limit)
    if actual_digest != manifest["sha256"] or actual_size != manifest["size_bytes"]:
        raise BackupIntegrityError("backup_artifact_digest_mismatch")

    return {
        "status": "verified",
        "key_id": key_id,
        "manifest": dict(manifest),
    }
