"""In-memory Ed25519 signing-key rotation for synthetic backup manifests.

The keyring keeps one caller-supplied private key for signing and a bounded
set of public keys for verification. Rotation replaces the active signer but
retains prior public keys so existing signed manifests remain verifiable.
No key is generated, persisted, serialized, fetched, or zeroized here.
"""
from threading import RLock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from .backup_integrity import (
    BackupIntegrityError,
    create_signed_backup_manifest,
    verify_signed_backup_manifest,
    _validate_key_id,
)


_DEFAULT_MAX_TRUSTED_KEYS = 8
_MAX_TRUSTED_KEYS = 16


def _public_bytes(key):
    return key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )


class SyntheticBackupSigningKeyring:
    """Caller-owned, bounded key-rotation contract for synthetic manifests.

    The initial private key and every replacement private key are supplied by
    the caller. Only the current private key is retained for signing; previous
    public keys remain trusted for verification until an external archive
    inventory review constructs a replacement keyring without them.
    """

    def __init__(
        self,
        *,
        active_key_id,
        active_private_key,
        trusted_public_keys=None,
        max_trusted_keys=_DEFAULT_MAX_TRUSTED_KEYS,
    ):
        self._active_key_id = _validate_key_id(active_key_id)
        if not isinstance(active_private_key, Ed25519PrivateKey):
            raise ValueError("backup_keyring_active_private_key_invalid")
        if (
            type(max_trusted_keys) is not int
            or not 1 <= max_trusted_keys <= _MAX_TRUSTED_KEYS
        ):
            raise ValueError("backup_keyring_capacity_invalid")
        if trusted_public_keys is None:
            trusted_public_keys = {}
        if type(trusted_public_keys) is not dict:
            raise ValueError("backup_keyring_trust_store_invalid")

        public_keys = {}
        for raw_key_id, public_key in trusted_public_keys.items():
            key_id = _validate_key_id(raw_key_id)
            if not isinstance(public_key, Ed25519PublicKey):
                raise ValueError("backup_keyring_public_key_invalid")
            public_keys[key_id] = public_key

        active_public_key = active_private_key.public_key()
        existing = public_keys.get(self._active_key_id)
        if (
            existing is not None
            and _public_bytes(existing) != _public_bytes(active_public_key)
        ):
            raise ValueError("backup_keyring_active_key_conflict")
        public_keys[self._active_key_id] = active_public_key
        if len(public_keys) > max_trusted_keys:
            raise ValueError("backup_keyring_capacity_exceeded")

        active_bytes = _public_bytes(active_public_key)
        if any(
            key_id != self._active_key_id
            and _public_bytes(key) == active_bytes
            for key_id, key in public_keys.items()
        ):
            raise ValueError("backup_keyring_public_key_reused")

        self._active_private_key = active_private_key
        self._public_keys = public_keys
        self._max_trusted_keys = max_trusted_keys
        self._lock = RLock()

    def sign(self, artifact_stream, metadata, *, max_artifact_bytes=2**63 - 1):
        """Sign with the current key while serializing against rotation."""
        with self._lock:
            return create_signed_backup_manifest(
                artifact_stream,
                metadata,
                signing_key=self._active_private_key,
                signing_key_id=self._active_key_id,
                max_artifact_bytes=max_artifact_bytes,
            )

    def verify(self, artifact_stream, envelope, *, max_artifact_bytes=2**63 - 1):
        """Verify with the bounded current-plus-historical public trust set."""
        with self._lock:
            trusted = dict(self._public_keys)
        return verify_signed_backup_manifest(
            artifact_stream,
            envelope,
            trusted_public_keys=trusted,
            max_artifact_bytes=max_artifact_bytes,
        )

    def rotate(self, new_key_id, new_private_key):
        """Make a caller-supplied key active and retain old public trust.

        Rotation is atomic. The old private key reference is dropped from the
        keyring; its public key remains available for historical manifests.
        A full trust set fails closed rather than silently evicting a key.
        """
        key_id = _validate_key_id(new_key_id)
        if not isinstance(new_private_key, Ed25519PrivateKey):
            raise ValueError("backup_keyring_new_private_key_invalid")
        new_public_key = new_private_key.public_key()
        new_public_bytes = _public_bytes(new_public_key)
        with self._lock:
            if key_id in self._public_keys:
                raise ValueError("backup_keyring_key_id_duplicate")
            if len(self._public_keys) >= self._max_trusted_keys:
                raise BackupIntegrityError("backup_keyring_capacity_reached")
            if any(
                _public_bytes(existing) == new_public_bytes
                for existing in self._public_keys.values()
            ):
                raise ValueError("backup_keyring_public_key_reused")
            self._public_keys[key_id] = new_public_key
            self._active_key_id = key_id
            self._active_private_key = new_private_key
            return self.snapshot()

    def snapshot(self):
        """Return non-secret keyring state; never expose key objects or bytes."""
        with self._lock:
            return {
                "active_key_id": self._active_key_id,
                "trusted_key_ids": tuple(sorted(self._public_keys)),
                "trusted_key_count": len(self._public_keys),
                "max_trusted_keys": self._max_trusted_keys,
            }
