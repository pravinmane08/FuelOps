"""Offline CRL revocation contracts using temporary synthetic certificates."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from postgres.certificate_health import (
    CertificateInspectionError,
    inspect_client_certificate_revocation,
)


class ClientCertificateRevocationTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc)
        self.directory = tempfile.TemporaryDirectory(prefix="fuelops-crl-")
        self.root = Path(self.directory.name)
        self.ca_key, self.ca = self.make_ca()
        self.client_key, self.client = self.make_client(
            self.ca, self.ca_key, serial=2001,
        )
        self.trust_path = self.write_pem("trust.pem", self.ca)
        self.client_path = self.write_pem("client.pem", self.client)
        self.crl_path = self.write_pem(
            "client.crl",
            self.make_crl(self.ca, self.ca_key),
        )

    def tearDown(self):
        self.directory.cleanup()

    @staticmethod
    def naive(value):
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def make_ca(
        self,
        *,
        name="synthetic-client-ca",
        key=None,
        key_cert_sign=True,
        crl_sign=True,
        not_before=None,
        not_after=None,
    ):
        key = key or rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        before = not_before or self.now - timedelta(days=1)
        after = not_after or self.now + timedelta(days=30)
        usage = x509.KeyUsage(
            digital_signature=False,
            content_commitment=False,
            key_encipherment=False,
            data_encipherment=False,
            key_agreement=False,
            key_cert_sign=key_cert_sign,
            crl_sign=crl_sign,
            encipher_only=None,
            decipher_only=None,
        )
        certificate = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(key.public_key())
            .serial_number(1001)
            .not_valid_before(self.naive(before))
            .not_valid_after(self.naive(after))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(usage, critical=True)
            .sign(key, hashes.SHA256())
        )
        return key, certificate

    def make_client(
        self,
        issuer,
        issuer_key,
        *,
        serial,
        client_auth=True,
        signer_key=None,
        not_before=None,
        not_after=None,
    ):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, "synthetic-metrics-client"),
        ])
        before = not_before or self.now - timedelta(days=1)
        after = not_after or self.now + timedelta(days=10)
        usage = x509.KeyUsage(
            digital_signature=True,
            content_commitment=False,
            key_encipherment=False,
            data_encipherment=False,
            key_agreement=False,
            key_cert_sign=False,
            crl_sign=False,
            encipher_only=None,
            decipher_only=None,
        )
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer.subject)
            .public_key(key.public_key())
            .serial_number(serial)
            .not_valid_before(self.naive(before))
            .not_valid_after(self.naive(after))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(usage, critical=True)
        )
        if client_auth:
            builder = builder.add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]),
                critical=False,
            )
        certificate = builder.sign(signer_key or issuer_key, hashes.SHA256())
        return key, certificate

    def make_crl(
        self,
        issuer,
        signer_key,
        *,
        revoked_serials=(),
        last_update=None,
        next_update=None,
        issuer_name=None,
        extensions=(),
    ):
        last_update = last_update or self.now - timedelta(minutes=1)
        next_update = next_update or self.now + timedelta(hours=1)
        builder = (
            x509.CertificateRevocationListBuilder()
            .issuer_name(issuer_name or issuer.subject)
            .last_update(self.naive(last_update))
            .next_update(self.naive(next_update))
        )
        for serial in revoked_serials:
            revoked = (
                x509.RevokedCertificateBuilder()
                .serial_number(serial)
                .revocation_date(self.naive(self.now - timedelta(minutes=1)))
                .build()
            )
            builder = builder.add_revoked_certificate(revoked)
        for extension, critical in extensions:
            builder = builder.add_extension(extension, critical=critical)
        return builder.sign(signer_key, hashes.SHA256())

    def write_pem(self, name, value):
        path = self.root / name
        path.write_bytes(value.public_bytes(serialization.Encoding.PEM))
        return path

    def inspect(self, *, client=None, crl=None, trust=None, **options):
        selected_crl = crl if crl is not None else self.make_crl(self.ca, self.ca_key)
        selected_client = client if client is not None else self.client
        selected_trust = trust if trust is not None else self.ca
        client_path = self.write_pem("input-client.pem", selected_client)
        crl_path = self.write_pem("input-client.crl", selected_crl)
        trust_path = self.write_pem("input-trust.pem", selected_trust)
        return inspect_client_certificate_revocation(
            client_path,
            crl_path,
            trust_path,
            now=self.now,
            **options,
        )

    def test_current_signed_crl_returns_only_safe_good_status(self):
        snapshot = self.inspect()
        self.assertEqual(snapshot.status, "good")
        self.assertGreater(snapshot.seconds_until_crl_expiry, 0)
        self.assertTrue(snapshot.crl_last_update_utc.endswith("Z"))
        self.assertTrue(snapshot.crl_next_update_utc.endswith("Z"))
        self.assertEqual(
            set(snapshot.__dataclass_fields__),
            {
                "status", "crl_last_update_utc", "crl_next_update_utc",
                "seconds_until_crl_expiry",
            },
        )

    def test_serial_present_in_signed_crl_is_revoked(self):
        crl = self.make_crl(
            self.ca, self.ca_key, revoked_serials=(self.client.serial_number,),
        )
        self.assertEqual(self.inspect(crl=crl).status, "revoked")

    def test_expired_and_future_crls_fail_closed(self):
        expired = self.make_crl(
            self.ca, self.ca_key,
            last_update=self.now - timedelta(days=2),
            next_update=self.now - timedelta(days=1),
        )
        future = self.make_crl(
            self.ca, self.ca_key,
            last_update=self.now + timedelta(minutes=1),
            next_update=self.now + timedelta(days=1),
        )
        self.assertEqual(self.inspect(crl=expired).status, "crl_expired")
        self.assertEqual(self.inspect(crl=future).status, "crl_not_yet_valid")

    def test_near_expiry_crl_is_reported_before_it_becomes_stale(self):
        crl = self.make_crl(
            self.ca, self.ca_key,
            next_update=self.now + timedelta(seconds=30),
        )
        self.assertEqual(
            self.inspect(crl=crl, minimum_crl_validity_seconds=60).status,
            "crl_expiring_soon",
        )

    def test_crl_signature_and_issuer_are_verified(self):
        rogue_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        bad_signature = self.make_crl(self.ca, rogue_key)
        wrong_issuer = self.make_crl(
            self.ca, self.ca_key,
            issuer_name=x509.Name([
                x509.NameAttribute(NameOID.COMMON_NAME, "other-synthetic-ca"),
            ]),
        )
        self.assertEqual(
            self.inspect(crl=bad_signature).status,
            "crl_signature_invalid",
        )
        self.assertEqual(
            self.inspect(crl=wrong_issuer).status,
            "crl_issuer_mismatch",
        )

    def test_client_certificate_signature_is_verified(self):
        rogue_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        _, forged = self.make_client(
            self.ca, self.ca_key, serial=2002, signer_key=rogue_key,
        )
        self.assertEqual(
            self.inspect(client=forged).status,
            "client_certificate_signature_invalid",
        )

    def test_issuer_must_be_present_exactly_once_in_trust_bundle(self):
        _, other_ca = self.make_ca(name="other-synthetic-ca")
        self.assertEqual(
            self.inspect(trust=other_ca).status,
            "issuer_not_found",
        )
        _, duplicate_ca = self.make_ca(
            name="synthetic-client-ca",
        )
        bundle = self.root / "ambiguous-trust.pem"
        bundle.write_bytes(
            self.ca.public_bytes(serialization.Encoding.PEM)
            + duplicate_ca.public_bytes(serialization.Encoding.PEM)
        )
        snapshot = inspect_client_certificate_revocation(
            self.client_path,
            self.crl_path,
            bundle,
            now=self.now,
        )
        self.assertEqual(snapshot.status, "issuer_ambiguous")

    def test_client_auth_eku_and_issuer_crl_sign_permission_are_required(self):
        _, no_eku = self.make_client(
            self.ca, self.ca_key, serial=2003, client_auth=False,
        )
        self.assertEqual(self.inspect(client=no_eku).status, "client_auth_missing")

        no_crl_key, no_crl_ca = self.make_ca(
            name="synthetic-no-crl-ca", crl_sign=False,
        )
        _, client = self.make_client(no_crl_ca, no_crl_key, serial=2004)
        crl = self.make_crl(no_crl_ca, no_crl_key)
        self.assertEqual(
            self.inspect(client=client, crl=crl, trust=no_crl_ca).status,
            "issuer_crl_sign_missing",
        )

    def test_delta_and_indirect_crls_are_rejected(self):
        delta = self.make_crl(
            self.ca,
            self.ca_key,
            extensions=((x509.DeltaCRLIndicator(1), True),),
        )
        indirect = self.make_crl(
            self.ca,
            self.ca_key,
            extensions=((
                x509.IssuingDistributionPoint(
                    full_name=None,
                    relative_name=None,
                    only_contains_user_certs=False,
                    only_contains_ca_certs=False,
                    only_some_reasons=None,
                    indirect_crl=True,
                    only_contains_attribute_certs=False,
                ),
                True,
            ),),
        )
        self.assertEqual(self.inspect(crl=delta).status, "delta_crl_unsupported")
        self.assertEqual(self.inspect(crl=indirect).status, "crl_scope_unsupported")

    def test_client_certificate_validity_is_checked(self):
        _, expired = self.make_client(
            self.ca, self.ca_key, serial=2005,
            not_before=self.now - timedelta(days=10),
            not_after=self.now - timedelta(days=1),
        )
        _, future = self.make_client(
            self.ca, self.ca_key, serial=2006,
            not_before=self.now + timedelta(days=1),
            not_after=self.now + timedelta(days=10),
        )
        self.assertEqual(self.inspect(client=expired).status, "client_certificate_expired")
        self.assertEqual(
            self.inspect(client=future).status,
            "client_certificate_not_yet_valid",
        )

    def test_malformed_or_oversized_material_fails_without_details(self):
        bad_crl = self.root / "bad.crl"
        bad_crl.write_text("synthetic invalid CRL", encoding="ascii")
        bad_cert = self.root / "bad-client.pem"
        bad_cert.write_text("synthetic invalid certificate", encoding="ascii")
        large_crl = self.root / "large.crl"
        large_crl.write_bytes(b"x" * (1024 * 1024 + 1))
        for cert_path, crl_path, trust_path in (
            (self.client_path, bad_crl, self.trust_path),
            (bad_cert, self.crl_path, self.trust_path),
            (self.client_path, large_crl, self.trust_path),
        ):
            with self.subTest(crl=crl_path.name), self.assertRaisesRegex(
                CertificateInspectionError,
                "metrics_client_revocation_inspection_failed",
            ) as caught:
                inspect_client_certificate_revocation(
                    cert_path, crl_path, trust_path, now=self.now,
                )
            self.assertNotIn(str(crl_path), str(caught.exception))

    def test_invalid_clock_and_unbounded_warning_window_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "metrics_certificate_clock_invalid"):
            inspect_client_certificate_revocation(
                self.client_path, self.crl_path, self.trust_path,
                now=datetime(2026, 12, 2, 3, 0),
            )
        with self.assertRaisesRegex(ValueError, "metrics_certificate_validity_window_invalid"):
            inspect_client_certificate_revocation(
                self.client_path, self.crl_path, self.trust_path,
                now=self.now, minimum_crl_validity_seconds=7 * 24 * 60 * 60 + 1,
            )


if __name__ == "__main__":
    unittest.main()
