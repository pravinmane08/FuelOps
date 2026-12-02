"""Offline PKIX client-certificate chain contracts with synthetic identities."""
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
    inspect_client_certificate_chain,
)


class ClientCertificateChainTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc)
        self.directory = tempfile.TemporaryDirectory(prefix="fuelops-chain-")
        self.root = Path(self.directory.name)
        self.root_key, self.root_ca = self.make_ca(
            "synthetic-root", path_length=2,
        )
        self.intermediate_key, self.intermediate = self.make_ca(
            "synthetic-intermediate",
            issuer=self.root_ca,
            issuer_key=self.root_key,
            path_length=0,
        )
        self.client_key, self.client = self.make_client(
            self.intermediate, self.intermediate_key, serial=3001,
        )
        self.client_path = self.write_bundle("client.pem", self.client)
        self.intermediate_path = self.write_bundle(
            "intermediates.pem", self.intermediate,
        )
        self.trust_path = self.write_bundle("trust.pem", self.root_ca)

    def tearDown(self):
        self.directory.cleanup()

    @staticmethod
    def naive(value):
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def make_ca(
        self,
        name,
        *,
        issuer=None,
        issuer_key=None,
        path_length=1,
        not_before=None,
        not_after=None,
        key_cert_sign=True,
        include_key_usage=True,
        is_ca=True,
        name_constraint=None,
    ):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, name),
        ])
        signer = issuer_key or key
        issuer_name = issuer.subject if issuer is not None else subject
        before = not_before or self.now - timedelta(days=1)
        after = not_after or self.now + timedelta(days=365)
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer_name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(self.naive(before))
            .not_valid_after(self.naive(after))
            .add_extension(
                x509.BasicConstraints(
                    ca=is_ca,
                    path_length=path_length if is_ca else None,
                ),
                critical=True,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    signer.public_key(),
                ),
                critical=False,
            )
        )
        if include_key_usage:
            builder = builder.add_extension(
                x509.KeyUsage(
                    digital_signature=False,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=key_cert_sign,
                    crl_sign=True,
                    encipher_only=None,
                    decipher_only=None,
                ),
                critical=True,
            )
        if name_constraint is not None:
            builder = builder.add_extension(
                x509.NameConstraints(
                    permitted_subtrees=[x509.DNSName(name_constraint)],
                    excluded_subtrees=None,
                ),
                critical=True,
            )
        return key, builder.sign(signer, hashes.SHA256())

    def make_client(
        self,
        issuer,
        issuer_key,
        *,
        serial,
        client_auth=True,
        key_size=2048,
        not_before=None,
        not_after=None,
        dns_name="metrics.synthetic.invalid",
        is_ca=False,
    ):
        key = rsa.generate_private_key(
            public_exponent=65537,
            key_size=key_size,
        )
        subject = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, "synthetic-metrics-client"),
        ])
        before = not_before or self.now - timedelta(days=1)
        after = not_after or self.now + timedelta(days=30)
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer.subject)
            .public_key(key.public_key())
            .serial_number(serial)
            .not_valid_before(self.naive(before))
            .not_valid_after(self.naive(after))
            .add_extension(
                x509.BasicConstraints(ca=is_ca, path_length=None),
                critical=True,
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=None,
                    decipher_only=None,
                ),
                critical=True,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    issuer_key.public_key(),
                ),
                critical=False,
            )
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName(dns_name)]),
                critical=False,
            )
        )
        if client_auth:
            builder = builder.add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]),
                critical=False,
            )
        return key, builder.sign(issuer_key, hashes.SHA256())

    def write_bundle(self, name, *certificates):
        path = self.root / name
        path.write_bytes(b"".join(
            certificate.public_bytes(serialization.Encoding.PEM)
            for certificate in certificates
        ))
        return path

    def inspect(
        self,
        *,
        client=None,
        intermediates=None,
        trust=None,
        **options,
    ):
        client_path = self.write_bundle(
            "input-client.pem",
            self.client if client is None else client,
        )
        selected_trust = [self.root_ca] if trust is None else (
            list(trust) if isinstance(trust, (list, tuple)) else [trust]
        )
        trust_path = self.write_bundle(
            "input-trust.pem",
            *selected_trust,
        )
        intermediate_path = None
        if intermediates is not None:
            intermediate_path = self.write_bundle(
                "input-intermediates.pem",
                *intermediates,
            )
        return inspect_client_certificate_chain(
            client_path,
            trust_path,
            intermediate_bundle_file=intermediate_path,
            now=self.now,
            **options,
        )

    def test_valid_intermediate_chain_returns_only_safe_metadata(self):
        snapshot = self.inspect(intermediates=[self.intermediate])
        self.assertEqual(snapshot.status, "valid")
        self.assertEqual(snapshot.chain_length, 3)
        self.assertGreater(snapshot.seconds_until_earliest_expiry, 0)
        self.assertTrue(snapshot.earliest_not_after_utc.endswith("Z"))
        self.assertEqual(
            set(snapshot.__dataclass_fields__),
            {
                "status",
                "chain_length",
                "earliest_not_after_utc",
                "seconds_until_earliest_expiry",
            },
        )
        self.assertNotIn("synthetic", repr(snapshot))

    def test_direct_trust_anchor_chain_needs_no_intermediate_bundle(self):
        _, client = self.make_client(
            self.root_ca, self.root_key, serial=3002,
        )
        snapshot = self.inspect(client=client)
        self.assertEqual(snapshot.status, "valid")
        self.assertEqual(snapshot.chain_length, 2)

    def test_missing_intermediate_and_untrusted_root_fail_closed(self):
        self.assertEqual(
            self.inspect().status,
            "chain_invalid",
        )
        _, wrong_root = self.make_ca("synthetic-wrong-root")
        self.assertEqual(
            self.inspect(
                intermediates=[self.intermediate],
                trust=wrong_root,
            ).status,
            "chain_invalid",
        )

    def test_path_length_constraint_is_enforced(self):
        root_key, root_ca = self.make_ca(
            "synthetic-zero-depth-root", path_length=0,
        )
        intermediate_key, intermediate = self.make_ca(
            "synthetic-too-deep-intermediate",
            issuer=root_ca,
            issuer_key=root_key,
            path_length=0,
        )
        _, client = self.make_client(
            intermediate, intermediate_key, serial=3003,
        )
        self.assertEqual(
            self.inspect(
                client=client,
                intermediates=[intermediate],
                trust=root_ca,
            ).status,
            "chain_invalid",
        )

    def test_name_constraints_are_enforced(self):
        root_key, root_ca = self.make_ca(
            "synthetic-constrained-root",
            path_length=2,
            name_constraint="synthetic.invalid",
        )
        intermediate_key, intermediate = self.make_ca(
            "synthetic-constrained-intermediate",
            issuer=root_ca,
            issuer_key=root_key,
            path_length=0,
        )
        _, allowed = self.make_client(
            intermediate,
            intermediate_key,
            serial=3004,
            dns_name="metrics.synthetic.invalid",
        )
        _, denied = self.make_client(
            intermediate,
            intermediate_key,
            serial=3005,
            dns_name="metrics.other.invalid",
        )
        self.assertEqual(
            self.inspect(
                client=allowed,
                intermediates=[intermediate],
                trust=root_ca,
            ).status,
            "valid",
        )
        self.assertEqual(
            self.inspect(
                client=denied,
                intermediates=[intermediate],
                trust=root_ca,
            ).status,
            "chain_invalid",
        )

    def test_client_auth_eku_and_non_ca_leaf_are_required(self):
        _, no_eku = self.make_client(
            self.intermediate,
            self.intermediate_key,
            serial=3006,
            client_auth=False,
        )
        _, ca_leaf = self.make_client(
            self.intermediate,
            self.intermediate_key,
            serial=3007,
            is_ca=True,
        )
        self.assertEqual(self.inspect(client=no_eku, intermediates=[self.intermediate]).status,
                         "client_auth_missing")
        self.assertEqual(self.inspect(client=ca_leaf, intermediates=[self.intermediate]).status,
                         "client_certificate_is_ca")

    def test_intermediate_must_be_ca_and_permit_key_cert_sign(self):
        _, non_ca = self.make_ca(
            "synthetic-non-ca",
            issuer=self.root_ca,
            issuer_key=self.root_key,
            is_ca=False,
        )
        self.assertEqual(
            self.inspect(intermediates=[non_ca]).status,
            "intermediate_not_ca",
        )
        _, no_usage = self.make_ca(
            "synthetic-no-key-cert-sign",
            issuer=self.root_ca,
            issuer_key=self.root_key,
            key_cert_sign=False,
        )
        self.assertEqual(
            self.inspect(intermediates=[no_usage]).status,
            "intermediate_key_cert_sign_missing",
        )

    def test_expired_and_future_client_certificates_are_rejected(self):
        _, expired = self.make_client(
            self.intermediate,
            self.intermediate_key,
            serial=3008,
            not_before=self.now - timedelta(days=10),
            not_after=self.now - timedelta(days=1),
        )
        _, future = self.make_client(
            self.intermediate,
            self.intermediate_key,
            serial=3009,
            not_before=self.now + timedelta(days=1),
            not_after=self.now + timedelta(days=10),
        )
        self.assertEqual(
            self.inspect(client=expired, intermediates=[self.intermediate]).status,
            "client_certificate_expired",
        )
        self.assertEqual(
            self.inspect(client=future, intermediates=[self.intermediate]).status,
            "client_certificate_not_yet_valid",
        )

    def test_rsa_key_strength_policy_rejects_weak_client_key(self):
        _, weak = self.make_client(
            self.intermediate,
            self.intermediate_key,
            serial=3010,
            key_size=1024,
        )
        self.assertEqual(
            self.inspect(client=weak, intermediates=[self.intermediate]).status,
            "key_too_weak",
        )

    def test_duplicate_certificates_across_bundles_are_rejected(self):
        with self.assertRaisesRegex(
            CertificateInspectionError,
            "metrics_client_chain_inspection_failed",
        ):
            self.inspect(
                intermediates=[self.intermediate],
                trust=[self.root_ca, self.intermediate],
            )

    def test_invalid_configuration_is_rejected(self):
        with self.assertRaisesRegex(
            ValueError,
            "metrics_certificate_chain_depth_invalid",
        ):
            self.inspect(intermediates=[self.intermediate], max_chain_depth=0)
        with self.assertRaisesRegex(
            ValueError,
            "metrics_certificate_rsa_strength_invalid",
        ):
            self.inspect(intermediates=[self.intermediate], minimum_rsa_bits=1024)
        with self.assertRaisesRegex(
            ValueError,
            "metrics_certificate_clock_invalid",
        ):
            inspect_client_certificate_chain(
                self.client_path,
                self.trust_path,
                intermediate_bundle_file=self.intermediate_path,
                now=datetime(2026, 12, 2, 3, 0),
            )


if __name__ == "__main__":
    unittest.main()
