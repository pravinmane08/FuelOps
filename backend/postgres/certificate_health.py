"""Explicit, secret-safe health inspection for private metrics TLS certificates.

This module is deliberately read-only. A separately managed controller may call
inspect_server_certificate on a bounded cadence and route the returned status
through an approved alert path. It never reads private keys, reloads a listener,
or starts a background thread.
"""
from dataclasses import dataclass
import base64
from datetime import datetime, timezone
import ipaddress
import math
import os
import re
import subprocess
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, ed448, rsa
from cryptography.x509.verification import PolicyBuilder, Store, VerificationError
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.x509.oid import ExtendedKeyUsageOID


_MAX_VALIDITY_WINDOW_SECONDS = 90 * 24 * 60 * 60
_MIN_COMMAND_TIMEOUT_SECONDS = 0.1
_MAX_COMMAND_TIMEOUT_SECONDS = 5.0
_DATE_FORMAT = "%b %d %H:%M:%S %Y GMT"


class CertificateInspectionError(RuntimeError):
    """Generic certificate inspection failure without path/tool diagnostics."""


@dataclass(frozen=True)
class CertificateHealthSnapshot:
    status: str
    not_before_utc: str
    not_after_utc: str
    seconds_until_expiry: int


def _bounded_integer(value, *, maximum, code):
    if type(value) is not int or value < 0 or value > maximum:
        raise ValueError(code)
    return value


def _bounded_timeout(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("metrics_certificate_timeout_invalid")
    if not math.isfinite(value) or not (
        _MIN_COMMAND_TIMEOUT_SECONDS <= value <= _MAX_COMMAND_TIMEOUT_SECONDS
    ):
        raise ValueError("metrics_certificate_timeout_invalid")
    return float(value)


def _utc_now(value):
    if value is None:
        return datetime.now(timezone.utc)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("metrics_certificate_clock_invalid")
    return value.astimezone(timezone.utc)


def _parse_openssl_date(value):
    try:
        return datetime.strptime(value, _DATE_FORMAT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        raise CertificateInspectionError("metrics_certificate_inspection_failed") from None


def _extension_section(output, extension_name):
    marker = f"X509v3 {extension_name}:"
    start = output.find(marker)
    if start < 0:
        return ""
    start += len(marker)
    following = re.search(r"\n\s*X509v3 [^\n]+:", output[start:])
    end = start + following.start() if following else len(output)
    return output[start:end]


def inspect_server_certificate(
    certificate_file,
    expected_host,
    *,
    minimum_validity_seconds=7 * 24 * 60 * 60,
    now=None,
    timeout_seconds=2.0,
):
    """Inspect validity, exact IP SAN and serverAuth EKU using OpenSSL.

    The expected host is an IPv4 literal because PrivateMetricsTLSServer only
    accepts IPv4 loopback/RFC1918 binds. Common Name fallback is intentionally
    not accepted. The returned snapshot contains no subject, file path, key,
    certificate bytes or OpenSSL diagnostic text.
    """
    try:
        host = ipaddress.ip_address(expected_host)
    except (TypeError, ValueError):
        raise ValueError("metrics_certificate_host_invalid") from None
    if not isinstance(expected_host, str) or not isinstance(host, ipaddress.IPv4Address):
        raise ValueError("metrics_certificate_host_invalid")

    minimum = _bounded_integer(
        minimum_validity_seconds,
        maximum=_MAX_VALIDITY_WINDOW_SECONDS,
        code="metrics_certificate_validity_window_invalid",
    )
    timeout = _bounded_timeout(timeout_seconds)
    current = _utc_now(now)

    try:
        path = os.path.abspath(os.fspath(certificate_file))
    except (TypeError, ValueError, OSError):
        raise ValueError("metrics_certificate_path_invalid") from None
    if not isinstance(path, str) or not path:
        raise ValueError("metrics_certificate_path_invalid")

    try:
        result = subprocess.run(
            [
                "openssl", "x509", "-in", path, "-noout",
                "-startdate", "-enddate",
                "-ext", "subjectAltName,extendedKeyUsage",
            ],
            check=False,
            capture_output=True,
            text=True,
            encoding="ascii",
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise CertificateInspectionError(
            "metrics_certificate_inspection_failed",
        ) from None

    if result.returncode != 0:
        raise CertificateInspectionError(
            "metrics_certificate_inspection_failed",
        ) from None

    dates = {}
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("notBefore="):
            dates["not_before"] = stripped.split("=", 1)[1]
        elif stripped.startswith("notAfter="):
            dates["not_after"] = stripped.split("=", 1)[1]
    if set(dates) != {"not_before", "not_after"}:
        raise CertificateInspectionError(
            "metrics_certificate_inspection_failed",
        ) from None

    not_before = _parse_openssl_date(dates["not_before"])
    not_after = _parse_openssl_date(dates["not_after"])
    if not_after <= not_before:
        raise CertificateInspectionError(
            "metrics_certificate_inspection_failed",
        ) from None

    san = _extension_section(result.stdout, "Subject Alternative Name")
    eku = _extension_section(result.stdout, "Extended Key Usage")
    expected_san = re.compile(
        rf"(?<![A-Za-z0-9.])IP Address:{re.escape(str(host))}(?![0-9.])",
    )
    seconds_until_expiry = int((not_after - current).total_seconds())

    if current < not_before:
        status = "not_yet_valid"
    elif seconds_until_expiry <= 0:
        status = "expired"
    elif not expected_san.search(san):
        status = "san_mismatch"
    elif "TLS Web Server Authentication" not in eku and "serverAuth" not in eku:
        status = "server_auth_missing"
    elif seconds_until_expiry <= minimum:
        status = "expiring_soon"
    else:
        status = "healthy"

    return CertificateHealthSnapshot(
        status=status,
        not_before_utc=not_before.isoformat().replace("+00:00", "Z"),
        not_after_utc=not_after.isoformat().replace("+00:00", "Z"),
        seconds_until_expiry=seconds_until_expiry,
    )


_MAX_CLIENT_CA_BUNDLE_BYTES = 1024 * 1024
_MAX_CLIENT_CA_CERTIFICATES = 8
_CLIENT_CA_PEM_PATTERN = re.compile(
    rb"-----BEGIN CERTIFICATE-----\s+([A-Za-z0-9+/=\s]+?)\s+-----END CERTIFICATE-----",
)


@dataclass(frozen=True)
class CertificateBundleHealthSnapshot:
    status: str
    certificate_count: int
    earliest_not_after_utc: str
    seconds_until_earliest_expiry: int


def _client_ca_pem_blocks(data):
    if not isinstance(data, bytes) or not data or len(data) > _MAX_CLIENT_CA_BUNDLE_BYTES:
        raise CertificateInspectionError("metrics_client_ca_inspection_failed")

    blocks = []
    seen_der = set()
    cursor = 0
    for match in _CLIENT_CA_PEM_PATTERN.finditer(data):
        if data[cursor:match.start()].strip():
            raise CertificateInspectionError("metrics_client_ca_inspection_failed")
        encoded = re.sub(rb"\s+", b"", match.group(1))
        try:
            der = base64.b64decode(encoded, validate=True)
        except Exception:
            raise CertificateInspectionError(
                "metrics_client_ca_inspection_failed",
            ) from None
        if not der or der in seen_der:
            raise CertificateInspectionError("metrics_client_ca_inspection_failed")
        seen_der.add(der)
        blocks.append(match.group(0).decode("ascii"))
        cursor = match.end()
        if len(blocks) > _MAX_CLIENT_CA_CERTIFICATES:
            raise CertificateInspectionError("metrics_client_ca_inspection_failed")

    if not blocks or data[cursor:].strip():
        raise CertificateInspectionError("metrics_client_ca_inspection_failed")
    return blocks


def inspect_client_ca_bundle(
    certificate_bundle_file,
    *,
    minimum_validity_seconds=7 * 24 * 60 * 60,
    now=None,
    timeout_seconds=2.0,
):
    """Inspect a bounded PEM client-CA bundle without reading private keys.

    Every certificate must be currently valid, explicitly assert CA:TRUE and
    permit keyCertSign. The bundle is unhealthy if any member is expired,
    not-yet-valid, not a CA, missing keyCertSign, or within the expiry warning
    window. The snapshot contains only a count and earliest expiry metadata.
    It does not validate chain relationships or revocation.
    """
    minimum = _bounded_integer(
        minimum_validity_seconds,
        maximum=_MAX_VALIDITY_WINDOW_SECONDS,
        code="metrics_certificate_validity_window_invalid",
    )
    timeout = _bounded_timeout(timeout_seconds)
    current = _utc_now(now)

    try:
        path = os.path.abspath(os.fspath(certificate_bundle_file))
    except (TypeError, ValueError, OSError):
        raise ValueError("metrics_certificate_path_invalid") from None
    if not isinstance(path, str) or not path:
        raise ValueError("metrics_certificate_path_invalid")

    try:
        with open(path, "rb") as stream:
            bundle = stream.read(_MAX_CLIENT_CA_BUNDLE_BYTES + 1)
    except (OSError, ValueError):
        raise CertificateInspectionError(
            "metrics_client_ca_inspection_failed",
        ) from None

    blocks = _client_ca_pem_blocks(bundle)
    facts = []
    for pem in blocks:
        try:
            result = subprocess.run(
                [
                    "openssl", "x509", "-noout", "-startdate", "-enddate",
                    "-ext", "basicConstraints,keyUsage",
                ],
                check=False,
                capture_output=True,
                text=True,
                encoding="ascii",
                errors="replace",
                input=pem,
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise CertificateInspectionError(
                "metrics_client_ca_inspection_failed",
            ) from None

        if result.returncode != 0 or not isinstance(result.stdout, str):
            raise CertificateInspectionError(
                "metrics_client_ca_inspection_failed",
            ) from None

        date_values = {}
        for line in result.stdout.splitlines():
            stripped = line.strip()
            if stripped.startswith("notBefore="):
                if "not_before" in date_values:
                    raise CertificateInspectionError(
                        "metrics_client_ca_inspection_failed",
                    ) from None
                date_values["not_before"] = stripped.split("=", 1)[1]
            elif stripped.startswith("notAfter="):
                if "not_after" in date_values:
                    raise CertificateInspectionError(
                        "metrics_client_ca_inspection_failed",
                    ) from None
                date_values["not_after"] = stripped.split("=", 1)[1]

        if set(date_values) != {"not_before", "not_after"}:
            raise CertificateInspectionError(
                "metrics_client_ca_inspection_failed",
            ) from None

        not_before = _parse_openssl_date(date_values["not_before"])
        not_after = _parse_openssl_date(date_values["not_after"])
        if not_after <= not_before:
            raise CertificateInspectionError(
                "metrics_client_ca_inspection_failed",
            ) from None

        basic_constraints = _extension_section(
            result.stdout, "Basic Constraints",
        )
        key_usage = _extension_section(result.stdout, "Key Usage")
        facts.append({
            "not_before": not_before,
            "not_after": not_after,
            "is_ca": "CA:TRUE" in {
                token.strip()
                for line in basic_constraints.splitlines()
                for token in line.split(",")
            },
            "can_sign_certificates": bool(
                {"Certificate Sign", "keyCertSign"} & {
                    token.strip()
                    for line in key_usage.splitlines()
                    for token in line.split(",")
                }
            ),
        })

    earliest_expiry = min(item["not_after"] for item in facts)
    seconds_until_expiry = int((earliest_expiry - current).total_seconds())

    if any(item["not_after"] <= current for item in facts):
        status = "expired"
    elif any(item["not_before"] > current for item in facts):
        status = "not_yet_valid"
    elif any(not item["is_ca"] for item in facts):
        status = "ca_constraint_missing"
    elif any(not item["can_sign_certificates"] for item in facts):
        status = "key_cert_sign_missing"
    elif seconds_until_expiry <= minimum:
        status = "expiring_soon"
    else:
        status = "healthy"

    return CertificateBundleHealthSnapshot(
        status=status,
        certificate_count=len(facts),
        earliest_not_after_utc=earliest_expiry.isoformat().replace("+00:00", "Z"),
        seconds_until_earliest_expiry=seconds_until_expiry,
    )


_MAX_CLIENT_CERTIFICATE_BYTES = 64 * 1024
_MAX_CLIENT_CRL_BYTES = 1024 * 1024
_MAX_CLIENT_CRL_WARNING_SECONDS = 7 * 24 * 60 * 60
_CLIENT_CRL_PEM_PATTERN = re.compile(
    rb"\A-----BEGIN X509 CRL-----\s+([A-Za-z0-9+/=\s]+?)\s+-----END X509 CRL-----\s*\Z",
)


@dataclass(frozen=True)
class ClientCertificateRevocationSnapshot:
    status: str
    crl_last_update_utc: str
    crl_next_update_utc: str
    seconds_until_crl_expiry: int


def _read_bounded_public_file(path, maximum_bytes, error_code):
    try:
        resolved = os.path.abspath(os.fspath(path))
    except (TypeError, ValueError, OSError):
        raise ValueError("metrics_certificate_path_invalid") from None
    if not isinstance(resolved, str) or not resolved:
        raise ValueError("metrics_certificate_path_invalid")
    try:
        with open(resolved, "rb") as stream:
            data = stream.read(maximum_bytes + 1)
    except (OSError, ValueError):
        raise CertificateInspectionError(error_code) from None
    if not data or len(data) > maximum_bytes:
        raise CertificateInspectionError(error_code)
    return data


def _load_single_client_certificate(data):
    try:
        blocks = _client_ca_pem_blocks(data)
        if len(blocks) != 1:
            raise ValueError
        return x509.load_pem_x509_certificate(blocks[0].encode("ascii"))
    except (CertificateInspectionError, TypeError, ValueError):
        raise CertificateInspectionError(
            "metrics_client_revocation_inspection_failed",
        ) from None


def _load_client_ca_certificates(data):
    try:
        blocks = _client_ca_pem_blocks(data)
        certificates = [
            x509.load_pem_x509_certificate(block.encode("ascii"))
            for block in blocks
        ]
    except (CertificateInspectionError, TypeError, ValueError):
        raise CertificateInspectionError(
            "metrics_client_revocation_inspection_failed",
        ) from None
    if not certificates:
        raise CertificateInspectionError(
            "metrics_client_revocation_inspection_failed",
        )
    return certificates


def _load_single_client_crl(data):
    normalized = data.strip()
    match = _CLIENT_CRL_PEM_PATTERN.fullmatch(normalized)
    if match is None:
        raise CertificateInspectionError(
            "metrics_client_revocation_inspection_failed",
        )
    try:
        encoded = re.sub(rb"\s+", b"", match.group(1))
        if not base64.b64decode(encoded, validate=True):
            raise ValueError
        return x509.load_pem_x509_crl(normalized)
    except (TypeError, ValueError):
        raise CertificateInspectionError(
            "metrics_client_revocation_inspection_failed",
        ) from None


def _has_unsupported_critical_extension(extensions):
    return any(
        extension.critical and isinstance(extension.value, x509.UnrecognizedExtension)
        for extension in extensions
    )


def _utc_text(value):
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def inspect_client_certificate_revocation(
    client_certificate_file,
    crl_file,
    trust_bundle_file,
    *,
    now=None,
    minimum_crl_validity_seconds=300,
):
    """Check one mTLS client certificate against a signed, current PEM CRL.

    This is a network-independent, direct-issuer check. The certificate issuer
    must be present exactly once in the configured CA bundle; that CA must be
    current, assert CA:TRUE, permit keyCertSign and cRLSign, and directly verify
    both the client certificate and CRL signatures. The client certificate
    must be current and explicitly allow clientAuth. Delta and indirect CRLs
    are rejected rather than partially interpreted.

    Only bounded public certificate, CRL and CA-bundle bytes are read. No
    private key, subject, issuer, serial, fingerprint, path, OCSP response or
    network resource is returned or fetched. A good result means only that
    this supplied CRL is current and does not list this certificate; it is
    not full PKIX path validation or an OCSP check.
    """
    minimum = _bounded_integer(
        minimum_crl_validity_seconds,
        maximum=_MAX_CLIENT_CRL_WARNING_SECONDS,
        code="metrics_certificate_validity_window_invalid",
    )
    current = _utc_now(now)

    client_data = _read_bounded_public_file(
        client_certificate_file,
        _MAX_CLIENT_CERTIFICATE_BYTES,
        "metrics_client_revocation_inspection_failed",
    )
    crl_data = _read_bounded_public_file(
        crl_file,
        _MAX_CLIENT_CRL_BYTES,
        "metrics_client_revocation_inspection_failed",
    )
    trust_data = _read_bounded_public_file(
        trust_bundle_file,
        _MAX_CLIENT_CA_BUNDLE_BYTES,
        "metrics_client_revocation_inspection_failed",
    )

    client = _load_single_client_certificate(client_data)
    crl = _load_single_client_crl(crl_data)
    authorities = _load_client_ca_certificates(trust_data)

    def snapshot(status):
        return ClientCertificateRevocationSnapshot(
            status=status,
            crl_last_update_utc=_utc_text(crl.last_update_utc),
            crl_next_update_utc=_utc_text(crl.next_update_utc)
            if crl.next_update_utc is not None else "",
            seconds_until_crl_expiry=int(
                (crl.next_update_utc - current).total_seconds()
            ) if crl.next_update_utc is not None else 0,
        )

    if _has_unsupported_critical_extension(client.extensions):
        return snapshot("client_certificate_critical_extension_unsupported")
    if current < client.not_valid_before_utc:
        return snapshot("client_certificate_not_yet_valid")
    if current >= client.not_valid_after_utc:
        return snapshot("client_certificate_expired")

    try:
        extended_usage = client.extensions.get_extension_for_class(
            x509.ExtendedKeyUsage,
        ).value
    except x509.ExtensionNotFound:
        return snapshot("client_auth_missing")
    if ExtendedKeyUsageOID.CLIENT_AUTH not in extended_usage:
        return snapshot("client_auth_missing")

    matching_issuers = [
        authority for authority in authorities
        if authority.subject == client.issuer
    ]
    if not matching_issuers:
        return snapshot("issuer_not_found")
    if len(matching_issuers) != 1:
        return snapshot("issuer_ambiguous")
    issuer = matching_issuers[0]

    if _has_unsupported_critical_extension(issuer.extensions):
        return snapshot("issuer_critical_extension_unsupported")
    try:
        constraints = issuer.extensions.get_extension_for_class(
            x509.BasicConstraints,
        ).value
    except x509.ExtensionNotFound:
        return snapshot("issuer_not_ca")
    if not constraints.ca:
        return snapshot("issuer_not_ca")

    try:
        key_usage = issuer.extensions.get_extension_for_class(
            x509.KeyUsage,
        ).value
    except x509.ExtensionNotFound:
        return snapshot("issuer_key_usage_missing")
    if not key_usage.key_cert_sign:
        return snapshot("issuer_key_cert_sign_missing")
    if not key_usage.crl_sign:
        return snapshot("issuer_crl_sign_missing")
    if current < issuer.not_valid_before_utc:
        return snapshot("issuer_not_yet_valid")
    if current >= issuer.not_valid_after_utc:
        return snapshot("issuer_expired")

    try:
        client.verify_directly_issued_by(issuer)
    except (InvalidSignature, UnsupportedAlgorithm, TypeError, ValueError):
        return snapshot("client_certificate_signature_invalid")

    if crl.issuer != issuer.subject:
        return snapshot("crl_issuer_mismatch")
    if _has_unsupported_critical_extension(crl.extensions):
        return snapshot("crl_critical_extension_unsupported")
    try:
        crl.extensions.get_extension_for_class(x509.DeltaCRLIndicator)
    except x509.ExtensionNotFound:
        pass
    else:
        return snapshot("delta_crl_unsupported")

    try:
        issuing_point = crl.extensions.get_extension_for_class(
            x509.IssuingDistributionPoint,
        ).value
    except x509.ExtensionNotFound:
        issuing_point = None
    if issuing_point is not None and (
        issuing_point.indirect_crl
        or issuing_point.only_contains_ca_certs
        or issuing_point.only_contains_attribute_certs
        or issuing_point.only_some_reasons is not None
    ):
        return snapshot("crl_scope_unsupported")

    try:
        signature_valid = crl.is_signature_valid(issuer.public_key())
    except (InvalidSignature, UnsupportedAlgorithm, TypeError, ValueError):
        signature_valid = False
    if not signature_valid:
        return snapshot("crl_signature_invalid")

    last_update = crl.last_update_utc
    next_update = crl.next_update_utc
    if next_update is None:
        return snapshot("crl_next_update_missing")
    if next_update <= last_update:
        return snapshot("crl_validity_invalid")
    if current < last_update:
        return snapshot("crl_not_yet_valid")
    if current >= next_update:
        return snapshot("crl_expired")

    if crl.get_revoked_certificate_by_serial_number(client.serial_number) is not None:
        return snapshot("revoked")
    if int((next_update - current).total_seconds()) <= minimum:
        return snapshot("crl_expiring_soon")
    return snapshot("good")


_MAX_CHAIN_DEPTH = 8
_MAX_RSA_PUBLIC_KEY_BITS = 8192
_ALLOWED_EC_CURVES = frozenset({"secp256r1", "secp384r1", "secp521r1"})


@dataclass(frozen=True)
class ClientCertificateChainSnapshot:
    status: str
    chain_length: int
    earliest_not_after_utc: str
    seconds_until_earliest_expiry: int


def _load_chain_certificate_bundle(path, *, allow_none=False):
    if path is None and allow_none:
        return []
    data = _read_bounded_public_file(
        path,
        _MAX_CLIENT_CA_BUNDLE_BYTES,
        "metrics_client_chain_inspection_failed",
    )
    try:
        blocks = _client_ca_pem_blocks(data)
        certificates = [
            x509.load_pem_x509_certificate(block.encode("ascii"))
            for block in blocks
        ]
    except (CertificateInspectionError, TypeError, ValueError, UnsupportedAlgorithm):
        raise CertificateInspectionError(
            "metrics_client_chain_inspection_failed",
        ) from None
    if not certificates or len(certificates) > _MAX_CLIENT_CA_CERTIFICATES:
        raise CertificateInspectionError(
            "metrics_client_chain_inspection_failed",
        )
    return certificates


def _load_chain_leaf_certificate(path):
    data = _read_bounded_public_file(
        path,
        _MAX_CLIENT_CERTIFICATE_BYTES,
        "metrics_client_chain_inspection_failed",
    )
    try:
        blocks = _client_ca_pem_blocks(data)
        if len(blocks) != 1:
            raise ValueError
        return x509.load_pem_x509_certificate(blocks[0].encode("ascii"))
    except (CertificateInspectionError, TypeError, ValueError, UnsupportedAlgorithm):
        raise CertificateInspectionError(
            "metrics_client_chain_inspection_failed",
        ) from None


def _chain_ca_policy_status(certificate, label):
    if _has_unsupported_critical_extension(certificate.extensions):
        return f"{label}_critical_extension_unsupported"
    try:
        constraints = certificate.extensions.get_extension_for_class(
            x509.BasicConstraints,
        )
    except x509.ExtensionNotFound:
        return f"{label}_basic_constraints_missing"
    if not constraints.critical or not constraints.value.ca:
        return f"{label}_not_ca"
    try:
        usage = certificate.extensions.get_extension_for_class(x509.KeyUsage)
    except x509.ExtensionNotFound:
        return f"{label}_key_usage_missing"
    if not usage.value.key_cert_sign:
        return f"{label}_key_cert_sign_missing"
    return None


def _chain_public_key_is_strong(public_key, minimum_rsa_bits):
    if isinstance(public_key, rsa.RSAPublicKey):
        numbers = public_key.public_numbers()
        return (
            minimum_rsa_bits <= public_key.key_size <= _MAX_RSA_PUBLIC_KEY_BITS
            and numbers.e >= 65537
        )
    if isinstance(public_key, ec.EllipticCurvePublicKey):
        return public_key.curve.name in _ALLOWED_EC_CURVES
    if isinstance(public_key, (ed25519.Ed25519PublicKey, ed448.Ed448PublicKey)):
        return True
    return False



def _verify_client_certificate_chain_objects(
    leaf,
    anchors,
    intermediates,
    current,
    max_chain_depth,
    minimum_rsa_bits,
):
    def rejected(status, chain=()):
        return status, tuple(chain)

    try:
        leaf_constraints = leaf.extensions.get_extension_for_class(
            x509.BasicConstraints,
        ).value
    except x509.ExtensionNotFound:
        return rejected("client_basic_constraints_missing")
    if leaf_constraints.ca:
        return rejected("client_certificate_is_ca")
    if current < leaf.not_valid_before_utc:
        return rejected("client_certificate_not_yet_valid")
    if current >= leaf.not_valid_after_utc:
        return rejected("client_certificate_expired")
    try:
        extended_usage = leaf.extensions.get_extension_for_class(
            x509.ExtendedKeyUsage,
        ).value
    except x509.ExtensionNotFound:
        return rejected("client_auth_missing")
    if ExtendedKeyUsageOID.CLIENT_AUTH not in extended_usage:
        return rejected("client_auth_missing")

    for anchor in anchors:
        status = _chain_ca_policy_status(anchor, "trust_anchor")
        if status:
            return rejected(status)
    for intermediate in intermediates:
        status = _chain_ca_policy_status(intermediate, "intermediate")
        if status:
            return rejected(status)

    fingerprints = [
        certificate.fingerprint(hashes.SHA256())
        for certificate in anchors + intermediates
    ]
    if len(set(fingerprints)) != len(fingerprints):
        raise CertificateInspectionError(
            "metrics_client_chain_inspection_failed",
        )
    if leaf.fingerprint(hashes.SHA256()) in set(fingerprints):
        raise CertificateInspectionError(
            "metrics_client_chain_inspection_failed",
        )

    try:
        verifier = (
            PolicyBuilder()
            .store(Store(anchors))
            .time(current)
            .max_chain_depth(max_chain_depth)
            .build_client_verifier()
        )
        verified = verifier.verify(leaf, intermediates)
        chain = tuple(verified.chain)
    except (
        VerificationError,
        InvalidSignature,
        UnsupportedAlgorithm,
        ValueError,
        TypeError,
    ):
        return rejected("chain_invalid")

    anchor_fingerprints = {
        certificate.fingerprint(hashes.SHA256())
        for certificate in anchors
    }
    if (
        len(chain) < 2
        or chain[0].fingerprint(hashes.SHA256()) != leaf.fingerprint(hashes.SHA256())
        or chain[-1].fingerprint(hashes.SHA256()) not in anchor_fingerprints
    ):
        return rejected("chain_invalid")
    if len(chain) - 2 > max_chain_depth:
        return rejected("chain_depth_exceeded", chain)

    for certificate in chain:
        if current < certificate.not_valid_before_utc:
            return rejected("chain_not_yet_valid", chain)
        if current >= certificate.not_valid_after_utc:
            return rejected("chain_expired", chain)
        if not _chain_public_key_is_strong(
            certificate.public_key(),
            minimum_rsa_bits,
        ):
            return rejected("key_too_weak", chain)

    return rejected("valid", chain)


def _client_chain_snapshot(status, chain, current):
    if not chain:
        return ClientCertificateChainSnapshot(status, 0, "", 0)
    earliest = min(certificate.not_valid_after_utc for certificate in chain)
    return ClientCertificateChainSnapshot(
        status=status,
        chain_length=len(chain),
        earliest_not_after_utc=earliest.isoformat().replace("+00:00", "Z"),
        seconds_until_earliest_expiry=int((earliest - current).total_seconds()),
    )


def _client_chain_options(now, max_chain_depth, minimum_rsa_bits):
    current = _utc_now(now)
    if type(max_chain_depth) is not int or not (
        1 <= max_chain_depth <= _MAX_CHAIN_DEPTH
    ):
        raise ValueError("metrics_certificate_chain_depth_invalid")
    if type(minimum_rsa_bits) is not int or not (
        2048 <= minimum_rsa_bits <= 4096
    ):
        raise ValueError("metrics_certificate_rsa_strength_invalid")
    return current


def inspect_client_certificate_chain(
    client_certificate_file,
    trust_bundle_file,
    *,
    intermediate_bundle_file=None,
    now=None,
    max_chain_depth=5,
    minimum_rsa_bits=2048,
):
    """Validate an mTLS client certificate to configured trust anchors offline.

    The pinned cryptography X.509 verifier builds and validates the client-auth
    path, including signatures, validity, CA/path-length constraints, name
    constraints and critical extensions. Intermediates are supplied separately
    from trust anchors; no AIA, DNS, HTTP, LDAP or other network retrieval is
    performed.

    Every configured trust anchor and intermediate must be a CA with a
    critical BasicConstraints CA:TRUE extension and keyCertSign permission.
    Public keys in the verified path must meet the fixed algorithm policy:
    RSA 2048-8192 bits with exponent >=65537, NIST P-256/P-384/P-521, Ed25519
    or Ed448. DSA and other curves are rejected.

    This function validates the certificate path but does not check
    revocation. Use inspect_client_certificate_chain_revocation when a
    complete, current CRL is available for every issuing CA in the path.
    """
    current = _client_chain_options(now, max_chain_depth, minimum_rsa_bits)
    leaf = _load_chain_leaf_certificate(client_certificate_file)
    anchors = _load_chain_certificate_bundle(trust_bundle_file)
    intermediates = _load_chain_certificate_bundle(
        intermediate_bundle_file,
        allow_none=True,
    )
    status, chain = _verify_client_certificate_chain_objects(
        leaf,
        anchors,
        intermediates,
        current,
        max_chain_depth,
        minimum_rsa_bits,
    )
    return _client_chain_snapshot(status, chain, current)


_MAX_CLIENT_CRL_BUNDLE_COUNT = _MAX_CHAIN_DEPTH + 1
_CLIENT_CRL_PEM_BLOCK_PATTERN = re.compile(
    rb"-----BEGIN X509 CRL-----\s+([A-Za-z0-9+/=\s]+?)\s+-----END X509 CRL-----",
)


@dataclass(frozen=True)
class ClientCertificateChainRevocationSnapshot:
    status: str
    chain_length: int
    earliest_not_after_utc: str
    seconds_until_earliest_expiry: int
    crl_count: int
    earliest_crl_next_update_utc: str
    seconds_until_earliest_crl_expiry: int


def _load_client_crl_bundle(data):
    if (
        not isinstance(data, bytes)
        or not data
        or len(data) > _MAX_CLIENT_CRL_BYTES
    ):
        raise CertificateInspectionError(
            "metrics_client_chain_revocation_inspection_failed",
        )

    crls = []
    seen_der = set()
    cursor = 0
    for match in _CLIENT_CRL_PEM_BLOCK_PATTERN.finditer(data):
        if data[cursor:match.start()].strip():
            raise CertificateInspectionError(
                "metrics_client_chain_revocation_inspection_failed",
            )
        encoded = re.sub(rb"\s+", b"", match.group(1))
        try:
            der = base64.b64decode(encoded, validate=True)
            if not der or der in seen_der:
                raise ValueError
            crl = x509.load_pem_x509_crl(match.group(0))
        except (TypeError, ValueError, UnsupportedAlgorithm):
            raise CertificateInspectionError(
                "metrics_client_chain_revocation_inspection_failed",
            ) from None
        seen_der.add(der)
        crls.append(crl)
        cursor = match.end()
        if len(crls) > _MAX_CLIENT_CRL_BUNDLE_COUNT:
            raise CertificateInspectionError(
                "metrics_client_chain_revocation_inspection_failed",
            )

    if not crls or data[cursor:].strip():
        raise CertificateInspectionError(
            "metrics_client_chain_revocation_inspection_failed",
        )
    return crls


def _client_crl_issuer_matches(crl, issuer):
    if crl.issuer != issuer.subject:
        return False
    try:
        authority = crl.extensions.get_extension_for_class(
            x509.AuthorityKeyIdentifier,
        ).value
    except x509.ExtensionNotFound:
        authority = None
    if authority is None:
        return True

    if authority.key_identifier is not None:
        try:
            subject_key_id = issuer.extensions.get_extension_for_class(
                x509.SubjectKeyIdentifier,
            ).value.digest
        except x509.ExtensionNotFound:
            subject_key_id = x509.SubjectKeyIdentifier.from_public_key(
                issuer.public_key(),
            ).digest
        if authority.key_identifier != subject_key_id:
            return False

    if (
        authority.authority_cert_serial_number is not None
        and authority.authority_cert_serial_number != issuer.serial_number
    ):
        return False
    if authority.authority_cert_issuer is not None:
        expected_issuer = x509.DirectoryName(issuer.issuer)
        if expected_issuer not in authority.authority_cert_issuer:
            return False
    return True


def _check_chain_certificate_crl(certificate, issuer, crl, current, minimum):
    if _has_unsupported_critical_extension(certificate.extensions):
        return "certificate_critical_extension_unsupported"

    issuer_status = _chain_ca_policy_status(issuer, "issuer")
    if issuer_status:
        return issuer_status
    try:
        key_usage = issuer.extensions.get_extension_for_class(
            x509.KeyUsage,
        ).value
    except x509.ExtensionNotFound:
        return "issuer_key_usage_missing"
    if not key_usage.crl_sign:
        return "issuer_crl_sign_missing"
    if current < issuer.not_valid_before_utc:
        return "issuer_not_yet_valid"
    if current >= issuer.not_valid_after_utc:
        return "issuer_expired"

    if not _client_crl_issuer_matches(crl, issuer):
        return "crl_issuer_mismatch"
    if _has_unsupported_critical_extension(crl.extensions):
        return "crl_critical_extension_unsupported"

    try:
        crl.extensions.get_extension_for_class(x509.DeltaCRLIndicator)
    except x509.ExtensionNotFound:
        pass
    else:
        return "delta_crl_unsupported"

    try:
        issuing_point = crl.extensions.get_extension_for_class(
            x509.IssuingDistributionPoint,
        ).value
    except x509.ExtensionNotFound:
        issuing_point = None
    if issuing_point is not None and (
        issuing_point.indirect_crl
        or issuing_point.only_contains_user_certs
        or issuing_point.only_contains_ca_certs
        or issuing_point.only_contains_attribute_certs
        or issuing_point.only_some_reasons is not None
    ):
        return "crl_scope_unsupported"

    for revoked in crl:
        if _has_unsupported_critical_extension(revoked.extensions):
            return "crl_entry_critical_extension_unsupported"
        try:
            revoked.extensions.get_extension_for_class(x509.CertificateIssuer)
        except x509.ExtensionNotFound:
            continue
        return "crl_scope_unsupported"

    try:
        signature_valid = crl.is_signature_valid(issuer.public_key())
    except (InvalidSignature, UnsupportedAlgorithm, TypeError, ValueError):
        signature_valid = False
    if not signature_valid:
        return "crl_signature_invalid"

    last_update = crl.last_update_utc
    next_update = crl.next_update_utc
    if next_update is None:
        return "crl_next_update_missing"
    if next_update <= last_update:
        return "crl_validity_invalid"
    if current < last_update:
        return "crl_not_yet_valid"
    if current >= next_update:
        return "crl_expired"

    if crl.get_revoked_certificate_by_serial_number(
        certificate.serial_number,
    ) is not None:
        return "revoked"
    if int((next_update - current).total_seconds()) <= minimum:
        return "crl_expiring_soon"
    return "good"


def inspect_client_certificate_chain_revocation(
    client_certificate_file,
    trust_bundle_file,
    crl_bundle_file,
    *,
    intermediate_bundle_file=None,
    now=None,
    max_chain_depth=5,
    minimum_rsa_bits=2048,
    minimum_crl_validity_seconds=300,
):
    """Validate a complete client-auth path and every issuing CA's signed CRL.

    The certificate path is built offline with the same PKIX, name-constraint,
    path-length, clientAuth and public-key policy as
    inspect_client_certificate_chain. The CRL bundle must contain exactly one
    current, directly issued, full CRL for every issuer in the verified path:
    the leaf issuer and each intermediate's issuer up to the trust anchor.

    CRLs are verified against the exact issuer certificate, including an
    AuthorityKeyIdentifier when present. Delta, indirect, reason-limited and
    distribution-point-scoped CRLs are rejected rather than partially applied.
    CRL distribution-point retrieval, OCSP, network access and automatic
    refresh are not performed. A missing, ambiguous, stale or unverifiable CRL
    fails closed. Only fixed statuses, chain length and aggregate expiry
    metadata are returned; certificate identities, serials, PEM, paths,
    private keys and parser diagnostics are never exposed.
    """
    current = _client_chain_options(now, max_chain_depth, minimum_rsa_bits)
    minimum = _bounded_integer(
        minimum_crl_validity_seconds,
        maximum=_MAX_CLIENT_CRL_WARNING_SECONDS,
        code="metrics_certificate_validity_window_invalid",
    )

    try:
        leaf = _load_chain_leaf_certificate(client_certificate_file)
        anchors = _load_chain_certificate_bundle(trust_bundle_file)
        intermediates = _load_chain_certificate_bundle(
            intermediate_bundle_file,
            allow_none=True,
        )
    except CertificateInspectionError:
        raise CertificateInspectionError(
            "metrics_client_chain_revocation_inspection_failed",
        ) from None
    crl_data = _read_bounded_public_file(
        crl_bundle_file,
        _MAX_CLIENT_CRL_BYTES,
        "metrics_client_chain_revocation_inspection_failed",
    )
    crls = _load_client_crl_bundle(crl_data)

    path_status, chain = _verify_client_certificate_chain_objects(
        leaf,
        anchors,
        intermediates,
        current,
        max_chain_depth,
        minimum_rsa_bits,
    )

    def snapshot(status, verified_crls=()):
        chain_snapshot = _client_chain_snapshot(path_status, chain, current)
        if not chain:
            return ClientCertificateChainRevocationSnapshot(
                status, 0, "", 0, 0, "", 0,
            )
        valid_crls = tuple(verified_crls)
        if not valid_crls:
            return ClientCertificateChainRevocationSnapshot(
                status,
                chain_snapshot.chain_length,
                chain_snapshot.earliest_not_after_utc,
                chain_snapshot.seconds_until_earliest_expiry,
                0,
                "",
                0,
            )
        earliest_crl_expiry = min(crl.next_update_utc for crl in valid_crls)
        return ClientCertificateChainRevocationSnapshot(
            status,
            chain_snapshot.chain_length,
            chain_snapshot.earliest_not_after_utc,
            chain_snapshot.seconds_until_earliest_expiry,
            len(valid_crls),
            _utc_text(earliest_crl_expiry),
            int((earliest_crl_expiry - current).total_seconds()),
        )

    if path_status != "valid":
        return snapshot(path_status)

    used_indexes = set()
    verified_crls = []
    warning = False
    for certificate, issuer in zip(chain[:-1], chain[1:]):
        matches = [
            (index, crl)
            for index, crl in enumerate(crls)
            if crl.issuer == issuer.subject
        ]
        if not matches:
            return snapshot("crl_missing", verified_crls)
        if len(matches) != 1:
            return snapshot("crl_ambiguous", verified_crls)
        index, crl = matches[0]
        if index in used_indexes:
            return snapshot("crl_ambiguous", verified_crls)
        used_indexes.add(index)

        status = _check_chain_certificate_crl(
            certificate,
            issuer,
            crl,
            current,
            minimum,
        )
        if status == "revoked":
            verified_crls.append(crl)
            return snapshot("revoked", verified_crls)
        if status == "crl_expiring_soon":
            verified_crls.append(crl)
            warning = True
            continue
        if status != "good":
            return snapshot(status, verified_crls)
        verified_crls.append(crl)

    if len(used_indexes) != len(crls):
        return snapshot("crl_issuer_unmatched", verified_crls)
    return snapshot("crl_expiring_soon" if warning else "good", verified_crls)
