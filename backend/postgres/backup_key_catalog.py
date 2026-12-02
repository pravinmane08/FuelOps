"""Durable public-key catalog and manifest-reference lifecycle.

Only Ed25519 public keys and opaque backup metadata are stored in PostgreSQL.
Private signing keys remain caller-owned. All operations are explicit, bounded
and scoped to a caller-provided idle READ COMMITTED connection lease.
"""
from datetime import datetime, timezone
import hashlib
import json
import re

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from postgres.backup_integrity import (
    BackupIntegrityError,
    _validate_key_id,
    verify_signed_backup_manifest,
)
from postgres.backup_keyring import SyntheticBackupSigningKeyring
from postgres.transaction_retry import run_command_transaction, run_read_transaction


_EVENT = "fuelops_backup_signing_key_catalog_v1"
_BACKUP_ID = re.compile(r"^backup-[a-z0-9][a-z0-9-]{0,47}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_DEFAULT_MAX_KEYS = 8
_MAX_KEYS = 16

_LOCK_KEYS_SQL = (
    "LOCK TABLE fuelops_backup_signing_key IN SHARE ROW EXCLUSIVE MODE"
)
_COUNT_KEYS_SQL = (
    "SELECT count(*) FROM fuelops_backup_signing_key WHERE status <> 'revoked'"
)
_SELECT_KEY_SQL = """
    SELECT key_id, public_key, fingerprint_sha256, status, revision,
           registered_at, activated_at, revoked_at, revocation_reason_code,
           updated_at
      FROM fuelops_backup_signing_key
     WHERE key_id = %s
"""
_INSERT_KEY_SQL = """
    INSERT INTO fuelops_backup_signing_key
        (key_id, public_key, fingerprint_sha256)
    VALUES (%s, %s, %s)
    RETURNING key_id, public_key, fingerprint_sha256, status, revision,
              registered_at, activated_at, revoked_at, revocation_reason_code,
              updated_at
"""
_INSERT_KEY_EVENT_SQL = """
    INSERT INTO fuelops_backup_signing_key_event
        (key_id, action, from_status, to_status, revision, reason_code)
    VALUES (%s, %s, %s, %s, %s, %s)
"""
_SELECT_REFERENCE_SQL = """
    SELECT backup_id, key_id, manifest_sha256, artifact_sha256,
           retained_until, recorded_at, released_at, release_reason_code,
           revision
      FROM fuelops_backup_manifest_key_reference
     WHERE backup_id = %s
"""
_INSERT_REFERENCE_SQL = """
    INSERT INTO fuelops_backup_manifest_key_reference
        (backup_id, key_id, manifest_sha256, artifact_sha256, retained_until)
    VALUES (%s, %s, %s, %s, %s)
    ON CONFLICT (backup_id) DO NOTHING
    RETURNING backup_id, key_id, manifest_sha256, artifact_sha256,
              retained_until, recorded_at, released_at, release_reason_code,
              revision
"""
_INSERT_REFERENCE_EVENT_SQL = """
    INSERT INTO fuelops_backup_manifest_key_reference_event
        (backup_id, key_id, action, revision, reason_code)
    VALUES (%s, %s, %s, %s, %s)
"""


def _deadline(deadline):
    if not callable(getattr(deadline, "remaining", None)):
        raise ValueError("backup_key_catalog_deadline_required")
    deadline.remaining()


def _public_key_bytes(public_key):
    if not isinstance(public_key, Ed25519PublicKey):
        raise ValueError("backup_key_catalog_public_key_invalid")
    return public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )


def _retained_until(value):
    if (not isinstance(value, datetime) or value.tzinfo is None
            or value.utcoffset() is None):
        raise ValueError("backup_key_catalog_retention_timestamp_invalid")
    return value.astimezone(timezone.utc)


def _valid_backup_id(value):
    return isinstance(value, str) and _BACKUP_ID.fullmatch(value) is not None


def _valid_digest(value):
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _key_snapshot(row, status=None):
    return {
        "event": _EVENT,
        "status": status or row[3],
        "key_id": row[0],
        "fingerprint_sha256": row[2],
        "revision": row[4],
        "registered_at": row[5],
        "activated_at": row[6],
        "revoked_at": row[7],
        "revocation_reason_code": row[8],
        "updated_at": row[9],
    }


def _reference_snapshot(row, status=None):
    return {
        "event": _EVENT,
        "status": status or ("released" if row[6] is not None else "retained"),
        "backup_id": row[0],
        "key_id": row[1],
        "manifest_sha256": row[2],
        "artifact_sha256": row[3],
        "retained_until": row[4],
        "recorded_at": row[5],
        "released_at": row[6],
        "release_reason_code": row[7],
        "revision": row[8],
    }


def _record_key_event(connection, row, action, from_status, reason_code=None):
    connection.execute(
        _INSERT_KEY_EVENT_SQL,
        (row[0], action, from_status, row[3], row[4], reason_code),
    )


def _record_reference_event(connection, row, action, reason_code=None):
    connection.execute(
        _INSERT_REFERENCE_EVENT_SQL,
        (row[0], row[1], action, row[8], reason_code),
    )


def _canonical_envelope_digest(envelope):
    try:
        encoded = json.dumps(
            envelope,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("ascii")
    except (TypeError, ValueError, UnicodeError):
        raise ValueError("backup_key_catalog_manifest_encoding_invalid") from None
    return hashlib.sha256(encoded).hexdigest()


class SyntheticBackupSigningKeyCatalog:
    """Durable public-key trust catalog for synthetic backup manifests.

    The catalog never accepts or stores private keys. Register a public key as
    staged, activate it explicitly, and keep previous keys verify-only while
    any retained manifest references them. Key retirement is blocked until
    every reference has an authorized archive-absence event.
    """

    def __init__(self, connection_scope, *, max_keys=_DEFAULT_MAX_KEYS):
        if not callable(connection_scope):
            raise ValueError("backup_key_catalog_connection_scope_required")
        if type(max_keys) is not int or not 1 <= max_keys <= _MAX_KEYS:
            raise ValueError("backup_key_catalog_capacity_invalid")
        self.connection_scope = connection_scope
        self.max_keys = max_keys

    def register_public_key(self, key_id, public_key, *, deadline):
        """Register a caller-supplied public key as staged; exact replay is safe."""
        _validate_key_id(key_id)
        raw = _public_key_bytes(public_key)
        fingerprint = hashlib.sha256(raw).hexdigest()
        _deadline(deadline)
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                connection.execute(_LOCK_KEYS_SQL)
                existing = connection.execute(
                    _SELECT_KEY_SQL + " FOR UPDATE", (key_id,),
                ).fetchone()
                if existing is not None:
                    if existing[3] == "revoked":
                        raise BackupIntegrityError("backup_key_catalog_key_revoked")
                    if bytes(existing[1]) == raw and existing[2] == fingerprint:
                        return _key_snapshot(existing, "unchanged")
                    raise ValueError("backup_key_catalog_key_id_conflict")

                reused = connection.execute(
                    "SELECT key_id FROM fuelops_backup_signing_key "
                    "WHERE fingerprint_sha256 = %s FOR UPDATE",
                    (fingerprint,),
                ).fetchone()
                if reused is not None:
                    raise ValueError("backup_key_catalog_public_key_reused")

                count_row = connection.execute(_COUNT_KEYS_SQL).fetchone()
                if (not count_row or type(count_row[0]) is not int
                        or count_row[0] >= self.max_keys):
                    raise ValueError("backup_key_catalog_capacity_reached")

                row = connection.execute(
                    _INSERT_KEY_SQL, (key_id, raw, fingerprint),
                ).fetchone()
                if row is None:
                    raise ValueError("backup_key_catalog_register_result_invalid")
                _record_key_event(connection, row, "registered", None)
                return _key_snapshot(row, "registered")

            return run_command_transaction(connection, write, deadline=deadline)

    def activate_key(self, key_id, *, deadline):
        """Atomically activate one staged/verify-only key and demote the prior signer."""
        _validate_key_id(key_id)
        _deadline(deadline)
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                connection.execute(_LOCK_KEYS_SQL)
                target = connection.execute(
                    _SELECT_KEY_SQL + " FOR UPDATE", (key_id,),
                ).fetchone()
                if target is None:
                    raise ValueError("backup_key_catalog_key_not_found")
                if target[3] == "revoked":
                    raise BackupIntegrityError("backup_key_catalog_key_revoked")
                if target[3] == "active":
                    return _key_snapshot(target, "unchanged")

                current = connection.execute(
                    """
                    SELECT key_id, public_key, fingerprint_sha256, status, revision,
                           registered_at, activated_at, revoked_at,
                           revocation_reason_code, updated_at
                      FROM fuelops_backup_signing_key
                     WHERE status = 'active'
                     FOR UPDATE
                    """
                ).fetchone()
                if current is not None:
                    demoted = connection.execute(
                        """
                        UPDATE fuelops_backup_signing_key
                           SET status = 'verify_only',
                               revision = revision + 1,
                               updated_at = GREATEST(
                                   transaction_timestamp(),
                                   updated_at + interval '1 microsecond'
                               )
                         WHERE key_id = %s
                        RETURNING key_id, public_key, fingerprint_sha256, status,
                                  revision, registered_at, activated_at, revoked_at,
                                  revocation_reason_code, updated_at
                        """,
                        (current[0],),
                    ).fetchone()
                    if demoted is None:
                        raise ValueError("backup_key_catalog_demotion_failed")
                    _record_key_event(connection, demoted, "demoted", "active")

                activated = connection.execute(
                    """
                    UPDATE fuelops_backup_signing_key
                       SET status = 'active',
                           activated_at = COALESCE(
                               activated_at, transaction_timestamp()
                           ),
                           revision = revision + 1,
                           updated_at = GREATEST(
                               transaction_timestamp(),
                               updated_at + interval '1 microsecond'
                           )
                     WHERE key_id = %s
                    RETURNING key_id, public_key, fingerprint_sha256, status,
                              revision, registered_at, activated_at, revoked_at,
                              revocation_reason_code, updated_at
                    """,
                    (key_id,),
                ).fetchone()
                if activated is None:
                    raise ValueError("backup_key_catalog_activation_failed")
                _record_key_event(connection, activated, "activated", target[3])
                return _key_snapshot(activated, "activated")

            return run_command_transaction(connection, write, deadline=deadline)

    def _read_catalog(self, connection):
        rows = connection.execute(
            """
            SELECT key_id, public_key, fingerprint_sha256, status, revision,
                   registered_at, activated_at, revoked_at,
                   revocation_reason_code, updated_at
              FROM fuelops_backup_signing_key
             ORDER BY key_id
            """
        ).fetchall()
        trusted = {}
        active_ids = []
        for row in rows:
            raw = bytes(row[1]) if isinstance(row[1], (bytes, bytearray, memoryview)) else None
            if (raw is None or len(raw) != 32
                    or hashlib.sha256(raw).hexdigest() != row[2]):
                raise BackupIntegrityError("backup_key_catalog_public_key_corrupt")
            try:
                public_key = Ed25519PublicKey.from_public_bytes(raw)
            except ValueError:
                raise BackupIntegrityError("backup_key_catalog_public_key_corrupt") from None
            if row[3] in ("active", "verify_only"):
                trusted[row[0]] = public_key
            if row[3] == "active":
                active_ids.append(row[0])
        if len(active_ids) > 1:
            raise BackupIntegrityError("backup_key_catalog_multiple_active_keys")
        if len(trusted) > self.max_keys:
            raise BackupIntegrityError("backup_key_catalog_trust_capacity_exceeded")
        return (active_ids[0] if active_ids else None), trusted

    def verification_keys(self, *, deadline):
        """Return a fresh public-only trust map for active and historical keys."""
        _deadline(deadline)
        with self.connection_scope(deadline=deadline) as connection:
            return run_read_transaction(
                connection,
                lambda: self._read_catalog(connection)[1],
                deadline=deadline,
            )

    def load_keyring(self, active_private_key, *, deadline, max_trusted_keys=None):
        """Compose the durable public trust set with a matching caller-owned signer."""
        if not isinstance(active_private_key, Ed25519PrivateKey):
            raise ValueError("backup_key_catalog_active_private_key_invalid")
        if max_trusted_keys is None:
            max_trusted_keys = self.max_keys
        _deadline(deadline)
        with self.connection_scope(deadline=deadline) as connection:
            active_id, trusted = run_read_transaction(
                connection,
                lambda: self._read_catalog(connection),
                deadline=deadline,
            )
        if active_id is None:
            raise BackupIntegrityError("backup_key_catalog_active_key_missing")
        active_public = trusted.get(active_id)
        if active_public is None:
            raise BackupIntegrityError("backup_key_catalog_active_key_missing")
        expected = active_public.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        supplied = _public_key_bytes(active_private_key.public_key())
        if supplied != expected:
            raise BackupIntegrityError("backup_key_catalog_signer_mismatch")
        return SyntheticBackupSigningKeyring(
            active_key_id=active_id,
            active_private_key=active_private_key,
            trusted_public_keys=trusted,
            max_trusted_keys=max_trusted_keys,
        )

    def record_verified_manifest(
        self, artifact_stream, envelope, *, retained_until, deadline,
    ):
        """Verify actual archive bytes and persist an immutable key reference."""
        retention = _retained_until(retained_until)
        _deadline(deadline)
        trusted = self.verification_keys(deadline=deadline)
        verified = verify_signed_backup_manifest(
            artifact_stream,
            envelope,
            trusted_public_keys=trusted,
        )
        manifest = verified["manifest"]
        key_id = verified["key_id"]
        backup_id = manifest["backup_id"]
        manifest_digest = _canonical_envelope_digest(envelope)
        artifact_digest = manifest["sha256"]
        if not _valid_backup_id(backup_id) or not _valid_digest(artifact_digest):
            raise ValueError("backup_key_catalog_manifest_identity_invalid")

        with self.connection_scope(deadline=deadline) as connection:
            def write():
                key_row = connection.execute(
                    "SELECT status FROM fuelops_backup_signing_key "
                    "WHERE key_id = %s FOR SHARE",
                    (key_id,),
                ).fetchone()
                if key_row is None or key_row[0] not in ("active", "verify_only"):
                    raise BackupIntegrityError("backup_key_catalog_key_not_trusted")

                row = connection.execute(
                    _INSERT_REFERENCE_SQL,
                    (backup_id, key_id, manifest_digest, artifact_digest, retention),
                ).fetchone()
                if row is None:
                    existing = connection.execute(
                        _SELECT_REFERENCE_SQL + " FOR UPDATE", (backup_id,),
                    ).fetchone()
                    if existing is None:
                        raise ValueError("backup_key_catalog_reference_result_invalid")
                    if (
                        existing[1], existing[2], existing[3], existing[4]
                    ) != (
                        key_id, manifest_digest, artifact_digest, retention,
                    ):
                        raise ValueError("backup_key_catalog_manifest_conflict")
                    return _reference_snapshot(
                        existing,
                        "unchanged" if existing[6] is None else "released",
                    )

                _record_reference_event(connection, row, "recorded")
                return _reference_snapshot(row, "recorded")

            return run_command_transaction(connection, write, deadline=deadline)

    def release_manifest_reference(
        self, backup_id, *, authorize_release, deadline,
    ):
        """Release one reference only after a trusted archive-inventory attestation."""
        if not _valid_backup_id(backup_id):
            raise ValueError("backup_key_catalog_backup_id_invalid")
        if not callable(authorize_release):
            raise ValueError("backup_key_catalog_release_authorizer_required")
        _deadline(deadline)
        with self.connection_scope(deadline=deadline) as connection:
            initial = run_read_transaction(
                connection,
                lambda: connection.execute(
                    _SELECT_REFERENCE_SQL, (backup_id,),
                ).fetchone(),
                deadline=deadline,
            )
        if initial is None:
            return {"event": _EVENT, "status": "not_found", "backup_id": backup_id}
        snapshot = _reference_snapshot(initial)
        if initial[6] is not None:
            return _reference_snapshot(initial, "unchanged")

        try:
            decision = authorize_release({
                "backup_id": snapshot["backup_id"],
                "key_id": snapshot["key_id"],
                "manifest_sha256": snapshot["manifest_sha256"],
                "artifact_sha256": snapshot["artifact_sha256"],
                "retained_until": snapshot["retained_until"],
            })
        except Exception:
            raise BackupIntegrityError(
                "backup_key_catalog_release_authorization_failed",
            ) from None
        if (type(decision) is not dict
                or set(decision) != {"authorized", "reason_code"}
                or decision["authorized"] is not True
                or decision["reason_code"] != "archive_absent"):
            raise BackupIntegrityError("backup_key_catalog_release_not_authorized")
        _deadline(deadline)

        with self.connection_scope(deadline=deadline) as connection:
            def write():
                current = connection.execute(
                    _SELECT_REFERENCE_SQL + " FOR UPDATE", (backup_id,),
                ).fetchone()
                if current is None:
                    return {"event": _EVENT, "status": "not_found", "backup_id": backup_id}
                if current[6] is not None:
                    return _reference_snapshot(current, "unchanged")
                if (
                    current[1], current[2], current[3], current[4], current[5]
                ) != (
                    initial[1], initial[2], initial[3], initial[4], initial[5],
                ):
                    raise BackupIntegrityError("backup_key_catalog_reference_changed")
                released = connection.execute(
                    """
                    UPDATE fuelops_backup_manifest_key_reference
                       SET released_at = transaction_timestamp(),
                           release_reason_code = 'archive_absent',
                           revision = revision + 1
                     WHERE backup_id = %s AND released_at IS NULL
                    RETURNING backup_id, key_id, manifest_sha256, artifact_sha256,
                              retained_until, recorded_at, released_at,
                              release_reason_code, revision
                    """,
                    (backup_id,),
                ).fetchone()
                if released is None:
                    raise ValueError("backup_key_catalog_release_failed")
                _record_reference_event(
                    connection, released, "released", "archive_absent",
                )
                return _reference_snapshot(released, "released")

            return run_command_transaction(connection, write, deadline=deadline)

    def retire_key(self, key_id, *, deadline):
        """Revoke a verify-only key only after all retained references are released."""
        _validate_key_id(key_id)
        _deadline(deadline)
        with self.connection_scope(deadline=deadline) as connection:
            def write():
                connection.execute(_LOCK_KEYS_SQL)
                row = connection.execute(
                    _SELECT_KEY_SQL + " FOR UPDATE", (key_id,),
                ).fetchone()
                if row is None:
                    raise ValueError("backup_key_catalog_key_not_found")
                if row[3] == "revoked":
                    return _key_snapshot(row, "unchanged")
                if row[3] != "verify_only":
                    raise ValueError("backup_key_catalog_key_not_verify_only")
                references = connection.execute(
                    """
                    SELECT count(*) FROM fuelops_backup_manifest_key_reference
                     WHERE key_id = %s AND released_at IS NULL
                    """,
                    (key_id,),
                ).fetchone()
                if not references or type(references[0]) is not int:
                    raise ValueError("backup_key_catalog_reference_count_invalid")
                if references[0] != 0:
                    raise BackupIntegrityError("backup_key_catalog_references_retained")
                revoked = connection.execute(
                    """
                    UPDATE fuelops_backup_signing_key
                       SET status = 'revoked',
                           revoked_at = transaction_timestamp(),
                           revocation_reason_code = 'retired',
                           revision = revision + 1,
                           updated_at = GREATEST(
                               transaction_timestamp(),
                               updated_at + interval '1 microsecond'
                           )
                     WHERE key_id = %s
                    RETURNING key_id, public_key, fingerprint_sha256, status,
                              revision, registered_at, activated_at, revoked_at,
                              revocation_reason_code, updated_at
                    """,
                    (key_id,),
                ).fetchone()
                if revoked is None:
                    raise ValueError("backup_key_catalog_retirement_failed")
                _record_key_event(connection, revoked, "retired", "verify_only", "retired")
                return _key_snapshot(revoked, "retired")

            return run_command_transaction(connection, write, deadline=deadline)

    def revoke_compromised_key(
        self, key_id, *, authorize_compromise, deadline,
    ):
        """Emergency revoke a key with an explicit trusted incident attestation."""
        _validate_key_id(key_id)
        if not callable(authorize_compromise):
            raise ValueError("backup_key_catalog_compromise_authorizer_required")
        _deadline(deadline)
        with self.connection_scope(deadline=deadline) as connection:
            initial = run_read_transaction(
                connection,
                lambda: connection.execute(_SELECT_KEY_SQL, (key_id,)).fetchone(),
                deadline=deadline,
            )
        if initial is None:
            return {"event": _EVENT, "status": "not_found", "key_id": key_id}
        if initial[3] == "revoked":
            return _key_snapshot(initial, "unchanged")
        try:
            decision = authorize_compromise({
                "key_id": initial[0],
                "fingerprint_sha256": initial[2],
                "status": initial[3],
                "revision": initial[4],
            })
        except Exception:
            raise BackupIntegrityError(
                "backup_key_catalog_compromise_authorization_failed",
            ) from None
        if (type(decision) is not dict
                or set(decision) != {"authorized", "reason_code"}
                or decision["authorized"] is not True
                or decision["reason_code"] != "key_compromised"):
            raise BackupIntegrityError("backup_key_catalog_compromise_not_authorized")
        _deadline(deadline)

        with self.connection_scope(deadline=deadline) as connection:
            def write():
                connection.execute(_LOCK_KEYS_SQL)
                row = connection.execute(
                    _SELECT_KEY_SQL + " FOR UPDATE", (key_id,),
                ).fetchone()
                if row is None:
                    return {"event": _EVENT, "status": "not_found", "key_id": key_id}
                if row[3] == "revoked":
                    return _key_snapshot(row, "unchanged")
                if (row[2], row[3], row[4]) != (initial[2], initial[3], initial[4]):
                    raise BackupIntegrityError("backup_key_catalog_key_changed")
                revoked = connection.execute(
                    """
                    UPDATE fuelops_backup_signing_key
                       SET status = 'revoked',
                           revoked_at = transaction_timestamp(),
                           revocation_reason_code = 'key_compromised',
                           revision = revision + 1,
                           updated_at = GREATEST(
                               transaction_timestamp(),
                               updated_at + interval '1 microsecond'
                           )
                     WHERE key_id = %s
                    RETURNING key_id, public_key, fingerprint_sha256, status,
                              revision, registered_at, activated_at, revoked_at,
                              revocation_reason_code, updated_at
                    """,
                    (key_id,),
                ).fetchone()
                if revoked is None:
                    raise ValueError("backup_key_catalog_compromise_revoke_failed")
                _record_key_event(
                    connection, revoked, "compromised", row[3], "key_compromised",
                )
                return _key_snapshot(revoked, "compromised")

            return run_command_transaction(connection, write, deadline=deadline)

    def snapshot(self, *, deadline):
        """Return non-secret key states and retained-manifest reference counts."""
        _deadline(deadline)
        with self.connection_scope(deadline=deadline) as connection:
            def read():
                rows = connection.execute(
                    """
                    SELECT k.key_id, k.fingerprint_sha256, k.status, k.revision,
                           k.registered_at, k.activated_at, k.revoked_at,
                           k.revocation_reason_code, k.updated_at,
                           count(r.backup_id) FILTER (WHERE r.released_at IS NULL),
                           count(r.backup_id)
                      FROM fuelops_backup_signing_key AS k
                      LEFT JOIN fuelops_backup_manifest_key_reference AS r
                        ON r.key_id = k.key_id
                     GROUP BY k.key_id
                     ORDER BY k.key_id
                    """
                ).fetchall()
                active = [row[0] for row in rows if row[2] == "active"]
                if len(active) > 1:
                    raise BackupIntegrityError(
                        "backup_key_catalog_multiple_active_keys",
                    )
                keys = []
                for row in rows:
                    if (type(row[3]) is not int or type(row[9]) is not int
                            or type(row[10]) is not int):
                        raise BackupIntegrityError("backup_key_catalog_snapshot_invalid")
                    keys.append({
                        "key_id": row[0],
                        "fingerprint_sha256": row[1],
                        "status": row[2],
                        "revision": row[3],
                        "registered_at": row[4],
                        "activated_at": row[5],
                        "revoked_at": row[6],
                        "revocation_reason_code": row[7],
                        "updated_at": row[8],
                        "retained_manifest_count": row[9],
                        "total_manifest_count": row[10],
                    })
                return {
                    "event": _EVENT,
                    "active_key_id": active[0] if active else None,
                    "trusted_key_count": sum(
                        1 for row in rows if row[2] in ("active", "verify_only")
                    ),
                    "catalog_key_count": len(rows),
                    "max_keys": self.max_keys,
                    "keys": tuple(keys),
                }
            return run_read_transaction(connection, read, deadline=deadline)
