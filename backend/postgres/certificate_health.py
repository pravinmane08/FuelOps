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
