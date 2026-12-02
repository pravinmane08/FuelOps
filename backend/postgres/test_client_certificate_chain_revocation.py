"""Offline full-chain CRL validation using temporary synthetic identities."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID, ObjectIdentifier

from postgres.certificate_health import (
    CertificateInspectionError,
    inspect_client_certificate_chain_revocation,
)


class ClientCertificateChainRevocationTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 2, 3, 0, tzinfo=timezone.utc)
        self.directory = tempfile.TemporaryDirectory(prefix="fuelops-chain-crl-")
        self.root = Path(self.directory.name)
        self.root_key, self.root_ca = self.make_ca(
            "synthetic-root", path_length=1,
        )
        self.intermediate_key, self.intermediate = self.make_ca(
            "synthetic-intermediate",
            issuer=self.root_ca,
            issuer_key=self.root_key,
            path_length=0,
        )
        self.client_key, self.client = self.make_client(
            self.intermediate, self.intermediate_key, serial=9001,
        )
        self.client_path = self.write_bundle("client.pem", self.client)
        self.intermediate_path = self.write_bundle(
            "intermediate.pem", self.intermediate,
        )
        self.trust_path = self.write_bundle("trust.pem", self.root_ca)
        self.leaf_crl = self.make_crl(
            self.intermediate, self.intermediate_key,
        )
        self.root_crl = self.make_crl(self.root_ca, self.root_key)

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
        crl_sign=True,
    ):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, name),
        ])
        signer = issuer_key or key
        before = self.now - timedelta(days=1)
        after = self.now + timedelta(days=365)
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer.subject if issuer is not None else subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(self.naive(before))
            .not_valid_after(self.naive(after))
            .add_extension(
                x509.BasicConstraints(ca=True, path_length=path_length),
                critical=True,
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=False,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=crl_sign,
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
                    signer.public_key(),
                ),
                critical=False,
            )
        )
        return key, builder.sign(signer, hashes.SHA256())

    def make_client(
        self,
        issuer,
        issuer_key,
        *,
        serial,
        not_before=None,
        not_after=None,
    ):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        before = not_before or self.now - timedelta(days=1)
        after = not_after or self.now + timedelta(days=30)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([
                x509.NameAttribute(NameOID.COMMON_NAME, "synthetic-client"),
            ]))
            .issuer_name(issuer.subject)
            .public_key(key.public_key())
            .serial_number(serial)
            .not_valid_before(self.naive(before))
            .not_valid_after(self.naive(after))
            .add_extension(
                x509.BasicConstraints(ca=False, path_length=None),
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
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]),
                critical=False,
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
                x509.SubjectAlternativeName([
                    x509.DNSName("client.synthetic.invalid"),
                ]),
                critical=False,
            )
            .sign(issuer_key, hashes.SHA256())
        )
        return key, certificate

    def make_crl(
        self,
        issuer,
        signer_key,
        *,
        revoked_serials=(),
        last_update=None,
        next_update=None,
        extensions=(),
        revoked_extensions=(),
    ):
        last_update = last_update or self.now - timedelta(minutes=1)
        next_update = next_update or self.now + timedelta(hours=1)
        builder = (
            x509.CertificateRevocationListBuilder()
            .issuer_name(issuer.subject)
            .last_update(self.naive(last_update))
            .next_update(self.naive(next_update))
        )
        for serial in revoked_serials:
            revoked = (
                x509.RevokedCertificateBuilder()
                .serial_number(serial)
                .revocation_date(self.naive(self.now - timedelta(minutes=1)))
            )
            for extension, critical in revoked_extensions:
                revoked = revoked.add_extension(extension, critical=critical)
            builder = builder.add_revoked_certificate(revoked.build())
        for extension, critical in extensions:
            builder = builder.add_extension(extension, critical=critical)
        return builder.sign(signer_key, hashes.SHA256())

    def write_bundle(self, name, *values):
        path = self.root / name
        path.write_bytes(b"".join(
            value.public_bytes(serialization.Encoding.PEM)
            for value in values
        ))
        return path

    def inspect(self, *, crls=None, client=None, intermediate=None, root=None,
                **options):
        selected_crls = (
            [self.leaf_crl, self.root_crl] if crls is None else list(crls)
        )
        client_path = self.write_bundle(
            "input-client.pem", self.client if client is None else client,
        )
        intermediate_value = (
            self.intermediate if intermediate is None else intermediate
        )
        intermediate_path = self.write_bundle(
            "input-intermediate.pem", intermediate_value,
        ) if intermediate_value is not False else None
        root_value = self.root_ca if root is None else root
        trust_path = self.write_bundle("input-trust.pem", root_value)
        crl_path = self.write_bundle("input-crls.pem", *selected_crls)
        return inspect_client_certificate_chain_revocation(
            client_path,
            trust_path,
            crl_path,
            intermediate_bundle_file=intermediate_path,
            now=self.now,
            **options,
        )

    def test_complete_intermediate_chain_requires_both_current_crls(self):
        snapshot = self.inspect()
        self.assertEqual(snapshot.status, "good")
        self.assertEqual(snapshot.chain_length, 3)
        self.assertEqual(snapshot.crl_count, 2)
        self.assertGreater(snapshot.seconds_until_earliest_expiry, 0)
        self.assertGreater(snapshot.seconds_until_earliest_crl_expiry, 0)
        self.assertTrue(snapshot.earliest_not_after_utc.endswith("Z"))
        self.assertTrue(snapshot.earliest_crl_next_update_utc.endswith("Z"))
        self.assertEqual(
            set(snapshot.__dataclass_fields__),
            {
                "status", "chain_length", "earliest_not_after_utc",
                "seconds_until_earliest_expiry", "crl_count",
                "earliest_crl_next_update_utc",
                "seconds_until_earliest_crl_expiry",
            },
        )
        self.assertNotIn("synthetic", repr(snapshot))

    def test_revoked_leaf_and_revoked_intermediate_are_detected(self):
        revoked_leaf_crl = self.make_crl(
            self.intermediate,
            self.intermediate_key,
            revoked_serials=(self.client.serial_number,),
        )
        self.assertEqual(
            self.inspect(crls=[revoked_leaf_crl, self.root_crl]).status,
            "revoked",
        )
        revoked_intermediate_crl = self.make_crl(
            self.root_ca,
            self.root_key,
            revoked_serials=(self.intermediate.serial_number,),
        )
        self.assertEqual(
            self.inspect(crls=[self.leaf_crl, revoked_intermediate_crl]).status,
            "revoked",
        )

    def test_every_issuer_in_the_path_must_have_a_crl(self):
        self.assertEqual(
            self.inspect(crls=[self.leaf_crl]).status,
            "crl_missing",
        )

    def test_expired_and_future_crls_fail_closed(self):
        expired = self.make_crl(
            self.root_ca,
            self.root_key,
            last_update=self.now - timedelta(days=2),
            next_update=self.now - timedelta(days=1),
        )
        future = self.make_crl(
            self.intermediate,
            self.intermediate_key,
            last_update=self.now + timedelta(minutes=1),
            next_update=self.now + timedelta(days=1),
        )
        self.assertEqual(
            self.inspect(crls=[self.leaf_crl, expired]).status,
            "crl_expired",
        )
        self.assertEqual(
            self.inspect(crls=[future, self.root_crl]).status,
            "crl_not_yet_valid",
        )

    def test_near_expiry_crl_is_reported(self):
        soon = self.make_crl(
            self.intermediate,
            self.intermediate_key,
            next_update=self.now + timedelta(seconds=30),
        )
        self.assertEqual(
            self.inspect(
                crls=[soon, self.root_crl],
                minimum_crl_validity_seconds=60,
            ).status,
            "crl_expiring_soon",
        )

    def test_crl_signature_and_authority_key_identifier_are_verified(self):
        rogue = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        invalid_signature = self.make_crl(self.intermediate, rogue)
        self.assertEqual(
            self.inspect(crls=[invalid_signature, self.root_crl]).status,
            "crl_signature_invalid",
        )
        wrong_aki = self.make_crl(
            self.intermediate,
            self.intermediate_key,
            extensions=((
                x509.AuthorityKeyIdentifier(
                    key_identifier=b"not-the-issuer-key",
                    authority_cert_issuer=None,
                    authority_cert_serial_number=None,
                ),
                False,
            ),),
        )
        self.assertEqual(
            self.inspect(crls=[wrong_aki, self.root_crl]).status,
            "crl_issuer_mismatch",
        )

    def test_issuer_must_permit_crl_signing(self):
        no_crl_key, no_crl_intermediate = self.make_ca(
            "synthetic-no-crl-sign",
            issuer=self.root_ca,
            issuer_key=self.root_key,
            path_length=0,
            crl_sign=False,
        )
        _, client = self.make_client(
            no_crl_intermediate, no_crl_key, serial=9002,
        )
        leaf_crl = self.make_crl(no_crl_intermediate, no_crl_key)
        root_crl = self.make_crl(self.root_ca, self.root_key)
        self.assertEqual(
            self.inspect(
                client=client,
                intermediate=no_crl_intermediate,
                crls=[leaf_crl, root_crl],
            ).status,
            "issuer_crl_sign_missing",
        )

    def test_delta_indirect_and_restricted_scope_crls_are_rejected(self):
        delta = self.make_crl(
            self.intermediate,
            self.intermediate_key,
            extensions=((x509.DeltaCRLIndicator(1), True),),
        )
        indirect = self.make_crl(
            self.intermediate,
            self.intermediate_key,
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
        restricted = self.make_crl(
            self.intermediate,
            self.intermediate_key,
            extensions=((
                x509.IssuingDistributionPoint(
                    full_name=None,
                    relative_name=None,
                    only_contains_user_certs=True,
                    only_contains_ca_certs=False,
                    only_some_reasons=None,
                    indirect_crl=False,
                    only_contains_attribute_certs=False,
                ),
                True,
            ),),
        )
        for crl in (delta, indirect, restricted):
            with self.subTest(crl=crl):
                self.assertEqual(
                    self.inspect(crls=[crl, self.root_crl]).status,
                    "delta_crl_unsupported"
                    if crl is delta else "crl_scope_unsupported",
                )

    def test_certificate_issuer_entry_is_rejected(self):
        indirect_entry = self.make_crl(
            self.intermediate,
            self.intermediate_key,
            revoked_serials=(self.client.serial_number,),
            revoked_extensions=((
                x509.CertificateIssuer([
                    x509.DirectoryName(self.intermediate.subject),
                ]),
                True,
            ),),
        )
        self.assertEqual(
            self.inspect(crls=[indirect_entry, self.root_crl]).status,
            "crl_scope_unsupported",
        )

    def test_unknown_critical_revoked_entry_extension_is_rejected(self):
        unknown = x509.UnrecognizedExtension(
            ObjectIdentifier("1.3.6.1.4.1.55555.1"),
            b"synthetic",
        )
        crl = self.make_crl(
            self.intermediate,
            self.intermediate_key,
            revoked_serials=(self.client.serial_number,),
            revoked_extensions=((unknown, True),),
        )
        self.assertEqual(
            self.inspect(crls=[crl, self.root_crl]).status,
            "crl_entry_critical_extension_unsupported",
        )

    def test_ambiguous_duplicate_and_unmatched_crls_fail_closed(self):
        second_leaf_crl = self.make_crl(
            self.intermediate,
            self.intermediate_key,
            next_update=self.now + timedelta(hours=2),
        )
        self.assertEqual(
            self.inspect(
                crls=[self.leaf_crl, second_leaf_crl, self.root_crl],
            ).status,
            "crl_ambiguous",
        )
        with self.assertRaisesRegex(
            CertificateInspectionError,
            "metrics_client_chain_revocation_inspection_failed",
        ):
            self.inspect(crls=[self.leaf_crl, self.leaf_crl, self.root_crl])

        _, other_key, other_ca = self.make_unrelated_ca()
        unrelated_crl = self.make_crl(other_ca, other_key)
        self.assertEqual(
            self.inspect(
                crls=[self.leaf_crl, self.root_crl, unrelated_crl],
            ).status,
            "crl_issuer_unmatched",
        )

    def make_unrelated_ca(self):
        key, certificate = self.make_ca("synthetic-unrelated")
        return certificate, key, certificate

    def test_missing_intermediate_does_not_skip_path_validation(self):
        self.assertEqual(
            self.inspect(intermediate=False).status,
            "chain_invalid",
        )

    def test_invalid_configuration_and_oversized_bundle_are_rejected(self):
        with self.assertRaisesRegex(
            ValueError,
            "metrics_certificate_validity_window_invalid",
        ):
            self.inspect(minimum_crl_validity_seconds=7 * 24 * 60 * 60 + 1)
        oversized = self.root / "oversized-crls.pem"
        oversized.write_bytes(b"x" * (1024 * 1024 + 1))
        with self.assertRaisesRegex(
            CertificateInspectionError,
            "metrics_client_chain_revocation_inspection_failed",
        ):
            inspect_client_certificate_chain_revocation(
                self.client_path,
                self.trust_path,
                oversized,
                intermediate_bundle_file=self.intermediate_path,
                now=self.now,
            )

    def test_crl_bundle_limit_covers_the_maximum_supported_path(self):
        variants = [
            self.make_crl(
                self.intermediate,
                self.intermediate_key,
                next_update=self.now + timedelta(hours=index + 1),
            )
            for index in range(8)
        ]
        nine_crls = [*variants, self.root_crl]
        self.assertEqual(
            self.inspect(crls=nine_crls).status,
            "crl_ambiguous",
        )

        tenth = self.make_crl(
            self.intermediate,
            self.intermediate_key,
            next_update=self.now + timedelta(hours=20),
        )
        with self.assertRaisesRegex(
            CertificateInspectionError,
            "metrics_client_chain_revocation_inspection_failed",
        ):
            self.inspect(crls=[*variants, tenth, self.root_crl])

    def test_direct_trust_anchor_chain_uses_one_root_crl(self):
        _, direct_client = self.make_client(
            self.root_ca, self.root_key, serial=9010,
        )
        snapshot = self.inspect(
            client=direct_client,
            intermediate=False,
            crls=[self.root_crl],
        )
        self.assertEqual(snapshot.status, "good")
        self.assertEqual(snapshot.chain_length, 2)
        self.assertEqual(snapshot.crl_count, 1)


if __name__ == "__main__":
    unittest.main()
