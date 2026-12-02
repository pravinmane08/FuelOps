"""Explicit, secret-safe health inspection for private metrics TLS certificates.

This module is deliberately read-only. A separately managed controller may call
inspect_server_certificate on a bounded cadence and route the returned status
through an approved alert path. It never reads private keys, reloads a listener,
or starts a background thread.
"""
from dataclasses import dataclass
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
