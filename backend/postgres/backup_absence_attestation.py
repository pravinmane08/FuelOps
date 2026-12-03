"""Single-use verifier for synthetic signed archive-absence attestations.

This is an injected authorization adapter for disposable tests only. It does
not inspect storage; a separate trusted inventory must produce the signed
statement. The verifier binds that statement to the exact catalog reference.
"""
import base64
import hashlib
import json
import re
import threading
from datetime import datetime, timedelta, timezone

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


_KEY_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_NONCE = re.compile(r"^[A-Za-z0-9_-]{22,86}$")


def canonical_attestation_bytes(statement):
    if type(statement) is not dict:
        raise ValueError("archive_absence_statement_invalid")
    try:
        return json.dumps(statement, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=True, allow_nan=False).encode("ascii")
    except (TypeError, ValueError, UnicodeError):
        raise ValueError("archive_absence_statement_invalid") from None


class SyntheticArchiveAbsenceAttestor:
    """Verify signed absence statements and return the catalog's exact decision shape.

    Required statement fields bind backup ID, signing key, manifest digest and
    artifact digest. A bounded age and single-use nonce prevent stale/replayed
    attestations within this verifier process. Persistent replay protection and
    trusted inventory operation remain external responsibilities.
    """

    def __init__(self, trusted_public_keys, *, attestation_provider, clock, max_age=timedelta(minutes=5), nonce_claim=None):
        if type(trusted_public_keys) is not dict or not trusted_public_keys:
            raise ValueError("archive_absence_trust_set_required")
        if not callable(attestation_provider):
            raise ValueError("archive_absence_provider_required")
        if not callable(clock):
            raise ValueError("archive_absence_clock_required")
        if not isinstance(max_age, timedelta) or not timedelta(seconds=1) <= max_age <= timedelta(hours=1):
            raise ValueError("archive_absence_max_age_invalid")
        normalized = {}
        for key_id, key in trusted_public_keys.items():
            if not isinstance(key_id, str) or not _KEY_ID.fullmatch(key_id) or not isinstance(key, Ed25519PublicKey):
                raise ValueError("archive_absence_trusted_key_invalid")
            normalized[key_id] = key
        self._keys = normalized
        self._provider = attestation_provider
        self._clock = clock
        if nonce_claim is not None and not callable(nonce_claim):
            raise ValueError("archive_absence_nonce_claim_invalid")
        self._max_age = max_age
        self._nonce_claim = nonce_claim
        self._used_nonces = set()
        self._lock = threading.Lock()

    def __call__(self, reference):
        required = {"backup_id", "key_id", "manifest_sha256", "artifact_sha256", "retained_until"}
        if type(reference) is not dict or set(reference) != required:
            raise ValueError("archive_absence_reference_invalid")
        try:
            signed = self._provider(dict(reference))
        except Exception:
            return {"authorized": False, "reason_code": "not_authorized"}
        return self.authorize({"reference": reference, "attestation": signed})

    def authorize(self, envelope):
        if type(envelope) is not dict or set(envelope) != {"reference", "attestation"}:
            return {"authorized": False, "reason_code": "not_authorized"}
        reference, signed = envelope["reference"], envelope["attestation"]
        if type(reference) is not dict or type(signed) is not dict:
            return {"authorized": False, "reason_code": "not_authorized"}
        if set(signed) != {"key_id", "statement", "signature"}:
            return {"authorized": False, "reason_code": "not_authorized"}
        key_id, statement, signature = signed["key_id"], signed["statement"], signed["signature"]
        key = self._keys.get(key_id) if isinstance(key_id, str) else None
        if key is None or type(statement) is not dict or not isinstance(signature, str):
            return {"authorized": False, "reason_code": "not_authorized"}
        try:
            encoded_signature = signature.encode("ascii")
            if not re.fullmatch(r"[A-Za-z0-9_-]{86}", signature):
                return {"authorized": False, "reason_code": "not_authorized"}
            raw_signature = base64.b64decode(
                encoded_signature + b"==", altchars=b"-_", validate=True,
            )
            if len(raw_signature) != 64 or base64.urlsafe_b64encode(
                raw_signature,
            ).decode("ascii").rstrip("=") != signature:
                return {"authorized": False, "reason_code": "not_authorized"}
            key.verify(raw_signature, canonical_attestation_bytes(statement))
        except (InvalidSignature, ValueError, UnicodeError):
            return {"authorized": False, "reason_code": "not_authorized"}
        expected = {
            "backup_id": reference.get("backup_id"),
            "catalog_key_id": reference.get("key_id"),
            "manifest_sha256": reference.get("manifest_sha256"),
            "artifact_sha256": reference.get("artifact_sha256"),
        }
        if any(statement.get(k) != v for k, v in expected.items()):
            return {"authorized": False, "reason_code": "not_authorized"}
        if statement.get("event") != "archive_absence_v1" or statement.get("result") != "archive_absent":
            return {"authorized": False, "reason_code": "not_authorized"}
        observed = statement.get("observed_at")
        nonce = statement.get("nonce")
        if not isinstance(observed, str) or not isinstance(nonce, str) or not _NONCE.fullmatch(nonce):
            return {"authorized": False, "reason_code": "not_authorized"}
        try:
            timestamp = datetime.fromisoformat(observed.replace("Z", "+00:00"))
            now = self._clock()
            if timestamp.tzinfo is None or now.tzinfo is None:
                raise ValueError
            age = now.astimezone(timezone.utc) - timestamp.astimezone(timezone.utc)
            if age < timedelta(0) or age > self._max_age:
                return {"authorized": False, "reason_code": "not_authorized"}
        except (TypeError, ValueError):
            return {"authorized": False, "reason_code": "not_authorized"}
        if self._nonce_claim is not None:
            try:
                claimed = self._nonce_claim(nonce, expires_at=timestamp.astimezone(timezone.utc) + self._max_age)
            except Exception:
                return {"authorized": False, "reason_code": "not_authorized"}
            if claimed is not True:
                return {"authorized": False, "reason_code": "not_authorized"}
        else:
            with self._lock:
                if nonce in self._used_nonces:
                    return {"authorized": False, "reason_code": "not_authorized"}
                self._used_nonces.add(nonce)
        return {"authorized": True, "reason_code": "archive_absent"}
