"""Synthetic client-CA bundle health contracts; all certificates are temporary."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from postgres.certificate_health import (
    CertificateInspectionError,
    inspect_client_ca_bundle,
)


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL is required for ephemeral certificate fixtures")
class ClientCaHealthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix="fuelops-client-ca-")
        root = Path(cls.directory.name)

        def make_certificate(name, *, days, basic_constraints, key_usage):
            key = root / f"{name}.key"
            cert = root / f"{name}.crt"
            subprocess.run(
                [
                    "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-sha256", "-days", str(days), "-keyout", str(key),
                    "-out", str(cert), "-subj", f"/CN={name}.synthetic.invalid",
                    "-addext", f"basicConstraints=critical,{basic_constraints}",
                    "-addext", f"keyUsage=critical,{key_usage}",
                ],
                check=True, capture_output=True, timeout=15,
            )
            return cert

        cls.ca = make_certificate(
            "client-ca", days=30, basic_constraints="CA:TRUE",
            key_usage="keyCertSign,cRLSign",
        )
        cls.expiring = make_certificate(
            "client-ca-expiring", days=1, basic_constraints="CA:TRUE",
            key_usage="keyCertSign,cRLSign",
        )
        cls.not_ca = make_certificate(
            "not-a-ca", days=30, basic_constraints="CA:FALSE",
            key_usage="digitalSignature",
        )
        cls.no_sign = make_certificate(
            "no-key-cert-sign", days=30, basic_constraints="CA:TRUE",
            key_usage="digitalSignature",
        )
        cls.invalid = root / "invalid.pem"
        cls.invalid.write_text("synthetic invalid certificate\n", encoding="ascii")
        cls.bundle = root / "bundle.pem"
        cls.bundle.write_bytes(cls.ca.read_bytes() + cls.expiring.read_bytes())
        cls.duplicate = root / "duplicate.pem"
        cls.duplicate.write_bytes(cls.ca.read_bytes() + cls.ca.read_bytes())
        cls.trailing = root / "trailing.pem"
        cls.trailing.write_bytes(cls.ca.read_bytes() + b"synthetic trailing material\n")

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def test_valid_client_ca_reports_only_minimal_bundle_metadata(self):
        snapshot = inspect_client_ca_bundle(self.ca)
        self.assertEqual(snapshot.status, "healthy")
        self.assertEqual(snapshot.certificate_count, 1)
        self.assertGreater(snapshot.seconds_until_earliest_expiry, 7 * 24 * 60 * 60)
        self.assertTrue(snapshot.earliest_not_after_utc.endswith("Z"))
        self.assertEqual(
            set(snapshot.__dataclass_fields__),
            {
                "status", "certificate_count", "earliest_not_after_utc",
                "seconds_until_earliest_expiry",
            },
        )

    def test_bundle_uses_earliest_expiry_and_counts_certificates(self):
        snapshot = inspect_client_ca_bundle(self.bundle)
        self.assertEqual(snapshot.status, "expiring_soon")
        self.assertEqual(snapshot.certificate_count, 2)
        self.assertLess(snapshot.seconds_until_earliest_expiry, 7 * 24 * 60 * 60)

    def test_expired_and_not_yet_valid_members_make_bundle_unhealthy(self):
        current = datetime.now(timezone.utc)
        expired = inspect_client_ca_bundle(
            self.ca, now=current + timedelta(days=31),
        )
        not_yet_valid = inspect_client_ca_bundle(
            self.ca, now=current - timedelta(days=1),
        )
        self.assertEqual(expired.status, "expired")
        self.assertLess(expired.seconds_until_earliest_expiry, 0)
        self.assertEqual(not_yet_valid.status, "not_yet_valid")

    def test_every_member_must_assert_ca_true(self):
        snapshot = inspect_client_ca_bundle(self.not_ca)
        self.assertEqual(snapshot.status, "ca_constraint_missing")

    def test_every_member_must_allow_certificate_signing(self):
        snapshot = inspect_client_ca_bundle(self.no_sign)
        self.assertEqual(snapshot.status, "key_cert_sign_missing")

    def test_duplicate_or_non_certificate_bundle_material_is_rejected(self):
        for path in (self.duplicate, self.trailing, self.invalid):
            with self.subTest(path=path.name), self.assertRaisesRegex(
                CertificateInspectionError,
                "metrics_client_ca_inspection_failed",
            ):
                inspect_client_ca_bundle(path)

    def test_oversized_bundle_is_rejected_before_openssl(self):
        with tempfile.TemporaryDirectory(prefix="fuelops-client-ca-large-") as directory:
            path = Path(directory) / "large.pem"
            path.write_bytes(b"x" * (1024 * 1024 + 1))
            with self.assertRaisesRegex(
                CertificateInspectionError,
                "metrics_client_ca_inspection_failed",
            ):
                inspect_client_ca_bundle(path)

    def test_openssl_timeout_is_bounded_and_sanitized(self):
        with patch(
            "postgres.certificate_health.subprocess.run",
            side_effect=subprocess.TimeoutExpired("openssl", 2),
        ):
            with self.assertRaisesRegex(
                CertificateInspectionError,
                "metrics_client_ca_inspection_failed",
            ):
                inspect_client_ca_bundle(self.ca)

    def test_configuration_rejects_invalid_windows_timeouts_and_clocks(self):
        cases = (
            {"minimum_validity_seconds": True},
            {"minimum_validity_seconds": 90 * 24 * 60 * 60 + 1},
            {"timeout_seconds": 0},
            {"timeout_seconds": 6},
            {"now": datetime.now()},
        )
        for options in cases:
            with self.subTest(options=options), self.assertRaises(ValueError):
                inspect_client_ca_bundle(self.ca, **options)


    def test_extension_tokens_must_match_exactly(self):
        current = datetime.now(timezone.utc)
        not_before = (current - timedelta(days=1)).strftime("%b %d %H:%M:%S %Y GMT")
        not_after = (current + timedelta(days=30)).strftime("%b %d %H:%M:%S %Y GMT")
        output = (
            f"notBefore={not_before}\n"
            f"notAfter={not_after}\n"
            "X509v3 Basic Constraints: critical\n"
            "    XCA:TRUE\n"
            "X509v3 Key Usage: critical\n"
            "    Certificate Sign Extended\n"
        )
        with patch(
            "postgres.certificate_health.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=output),
        ):
            snapshot = inspect_client_ca_bundle(self.ca, now=current)
        self.assertEqual(snapshot.status, "ca_constraint_missing")

        output = output.replace("XCA:TRUE", "CA:TRUE")
        with patch(
            "postgres.certificate_health.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=output),
        ):
            snapshot = inspect_client_ca_bundle(self.ca, now=current)
        self.assertEqual(snapshot.status, "key_cert_sign_missing")


if __name__ == "__main__":
    unittest.main()
