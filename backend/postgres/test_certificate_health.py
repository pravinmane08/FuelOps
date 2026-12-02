"""Synthetic certificate-health contracts; all fixtures are temporary."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from postgres.certificate_health import (
    CertificateInspectionError,
    inspect_server_certificate,
)


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL is required for ephemeral certificate fixtures")
class CertificateHealthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix="fuelops-cert-health-")
        root = Path(cls.directory.name)

        def make_certificate(name, *, days, san, eku):
            key = root / f"{name}.key"
            cert = root / f"{name}.crt"
            subprocess.run(
                [
                    "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-sha256", "-days", str(days), "-keyout", str(key),
                    "-out", str(cert), "-subj", f"/CN={name}.synthetic.invalid",
                    "-addext", f"subjectAltName={san}",
                    "-addext", f"extendedKeyUsage={eku}",
                ],
                check=True, capture_output=True, timeout=15,
            )
            return cert

        cls.healthy = make_certificate(
            "healthy", days=30, san="IP:127.0.0.1", eku="serverAuth",
        )
        cls.mismatch = make_certificate(
            "mismatch", days=30, san="IP:127.0.0.2", eku="serverAuth",
        )
        cls.client_only = make_certificate(
            "client-only", days=30, san="IP:127.0.0.1", eku="clientAuth",
        )
        cls.short_lived = make_certificate(
            "short-lived", days=1, san="IP:127.0.0.1", eku="serverAuth",
        )
        cls.invalid = root / "invalid.crt"
        cls.invalid.write_text("synthetic invalid certificate\n", encoding="ascii")

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def test_healthy_certificate_reports_only_safe_metadata(self):
        snapshot = inspect_server_certificate(self.healthy, "127.0.0.1")
        self.assertEqual(snapshot.status, "healthy")
        self.assertGreater(snapshot.seconds_until_expiry, 7 * 24 * 60 * 60)
        self.assertTrue(snapshot.not_before_utc.endswith("Z"))
        self.assertTrue(snapshot.not_after_utc.endswith("Z"))
        self.assertFalse(hasattr(snapshot, "certificate_file"))

    def test_expiring_soon_certificate_is_flagged(self):
        snapshot = inspect_server_certificate(
            self.short_lived, "127.0.0.1",
            minimum_validity_seconds=7 * 24 * 60 * 60,
        )
        self.assertEqual(snapshot.status, "expiring_soon")

    def test_exact_ip_san_is_required_without_common_name_fallback(self):
        snapshot = inspect_server_certificate(self.mismatch, "127.0.0.1")
        self.assertEqual(snapshot.status, "san_mismatch")

    def test_server_auth_extended_key_usage_is_required(self):
        snapshot = inspect_server_certificate(self.client_only, "127.0.0.1")
        self.assertEqual(snapshot.status, "server_auth_missing")

    def test_clock_can_identify_not_yet_valid_and_expired_certificates(self):
        current = datetime.now(timezone.utc)
        not_yet_valid = inspect_server_certificate(
            self.healthy, "127.0.0.1", now=current - timedelta(days=31),
        )
        expired = inspect_server_certificate(
            self.healthy, "127.0.0.1", now=current + timedelta(days=31),
        )
        self.assertEqual(not_yet_valid.status, "not_yet_valid")
        self.assertEqual(expired.status, "expired")
        self.assertLess(expired.seconds_until_expiry, 0)

    def test_invalid_certificate_fails_without_path_or_openssl_details(self):
        with self.assertRaisesRegex(
            CertificateInspectionError,
            "metrics_certificate_inspection_failed",
        ) as caught:
            inspect_server_certificate(self.invalid, "127.0.0.1")
        self.assertNotIn(str(self.invalid), str(caught.exception))

    def test_openssl_timeout_is_bounded_and_sanitized(self):
        with patch(
            "postgres.certificate_health.subprocess.run",
            side_effect=subprocess.TimeoutExpired("openssl", 2),
        ):
            with self.assertRaisesRegex(
                CertificateInspectionError,
                "metrics_certificate_inspection_failed",
            ):
                inspect_server_certificate(self.healthy, "127.0.0.1")

    def test_configuration_rejects_unbounded_or_invalid_inputs(self):
        cases = (
            ({"expected_host": "localhost"},),
            ({"expected_host": "::1"},),
            ({"minimum_validity_seconds": True},),
            ({"minimum_validity_seconds": 90 * 24 * 60 * 60 + 1},),
            ({"timeout_seconds": 0},),
            ({"timeout_seconds": 10},),
            ({"now": datetime.now()},),
        )
        for (kwargs,) in cases:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                options = dict(kwargs)
                host = options.pop("expected_host", "127.0.0.1")
                inspect_server_certificate(self.healthy, host, **options)


if __name__ == "__main__":
    unittest.main()
