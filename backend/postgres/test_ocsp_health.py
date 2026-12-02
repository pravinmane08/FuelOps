"""Offline OCSP verification contracts using temporary synthetic certificates."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.x509 import ocsp
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from postgres.ocsp_health import inspect_client_certificate_ocsp_response


class ClientCertificateOCSPTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.temp = tempfile.TemporaryDirectory(prefix="fuelops-ocsp-")
        self.root = Path(self.temp.name)
        self.root_key, self.root_ca = self.make_ca("synthetic-root", path_length=2)
        self.intermediate_key, self.intermediate = self.make_ca(
            "synthetic-intermediate",
            issuer=self.root_ca,
            issuer_key=self.root_key,
            path_length=0,
        )
        self.client_key, self.client = self.make_client(
            self.intermediate, self.intermediate_key, serial=7001,
        )
        self.client_path = self.write_bundle("client.pem", self.client)
        self.intermediate_path = self.write_bundle(
            "intermediates.pem", self.intermediate,
        )
        self.trust_path = self.write_bundle("trust.pem", self.root_ca)
        self.response_path = self.write_response("response.der", self.make_response())

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def naive(value):
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def make_ca(self, name, *, issuer=None, issuer_key=None, path_length=1):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        signer = issuer_key or key
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer.subject if issuer is not None else subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(self.naive(self.now - timedelta(days=1)))
            .not_valid_after(self.naive(self.now + timedelta(days=365)))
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
                    crl_sign=True,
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
                x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()),
                critical=False,
            )
        )
        return key, builder.sign(signer, hashes.SHA256())

    def make_client(self, issuer, issuer_key, *, serial, client_auth=True):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, "synthetic-metrics-client"),
        ])
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer.subject)
            .public_key(key.public_key())
            .serial_number(serial)
            .not_valid_before(self.naive(self.now - timedelta(days=1)))
            .not_valid_after(self.naive(self.now + timedelta(days=30)))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.SubjectAlternativeName([
                    x509.DNSName("metrics.synthetic.invalid"),
                ]),
                critical=False,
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
                x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()),
                critical=False,
            )
        )
        if client_auth:
            builder = builder.add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]),
                critical=False,
            )
        return key, builder.sign(issuer_key, hashes.SHA256())

    def make_responder(self, issuer, issuer_key, *, ocsp_eku=True):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, "synthetic-ocsp-responder"),
        ])
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer.subject)
            .public_key(key.public_key())
            .serial_number(8001)
            .not_valid_before(self.naive(self.now - timedelta(days=1)))
            .not_valid_after(self.naive(self.now + timedelta(days=30)))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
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
        )
        if ocsp_eku:
            builder = builder.add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.OCSP_SIGNING]),
                critical=False,
            )
        return key, builder.sign(issuer_key, hashes.SHA256())

    def make_response(
        self,
        *,
        leaf=None,
        issuer=None,
        signer_key=None,
        signer_certificate=None,
        status=ocsp.OCSPCertStatus.GOOD,
        this_update=None,
        next_update="default",
        nonce=None,
        critical_extension=False,
    ):
        leaf = self.client if leaf is None else leaf
        issuer = self.intermediate if issuer is None else issuer
        signer_key = self.intermediate_key if signer_key is None else signer_key
        signer_certificate = issuer if signer_certificate is None else signer_certificate
        this_update = self.now - timedelta(minutes=1) if this_update is None else this_update
        if next_update == "default":
            next_update = self.now + timedelta(hours=1)
        builder = ocsp.OCSPResponseBuilder().add_response(
            cert=leaf,
            issuer=issuer,
            algorithm=hashes.SHA1(),
            cert_status=status,
            this_update=self.naive(this_update),
            next_update=self.naive(next_update) if next_update is not None else None,
            revocation_time=(
                self.naive(self.now - timedelta(minutes=5))
                if status == ocsp.OCSPCertStatus.REVOKED else None
            ),
            revocation_reason=(
                x509.ReasonFlags.key_compromise
                if status == ocsp.OCSPCertStatus.REVOKED else None
            ),
        ).responder_id(ocsp.OCSPResponderEncoding.HASH, signer_certificate)
        if signer_certificate != issuer:
            builder = builder.certificates([signer_certificate])
        if nonce is not None:
            builder = builder.add_extension(x509.OCSPNonce(nonce), critical=False)
        if critical_extension:
            builder = builder.add_extension(
                x509.UnrecognizedExtension(
                    x509.ObjectIdentifier("1.2.3.4.99"),
                    b"\x05\x00",
                ),
                critical=True,
            )
        return builder.sign(signer_key, hashes.SHA256()).public_bytes(
            serialization.Encoding.DER,
        )

    def write_bundle(self, name, *certificates):
        path = self.root / name
        path.write_bytes(b"".join(
            certificate.public_bytes(serialization.Encoding.PEM)
            for certificate in certificates
        ))
        return path

    def write_response(self, name, response):
        path = self.root / name
        path.write_bytes(response)
        return path

    def inspect(self, response=None, **options):
        response_path = self.response_path
        if response is not None:
            response_path = self.write_response("input-response.der", response)
        return inspect_client_certificate_ocsp_response(
            self.client_path,
            self.trust_path,
            response_path,
            intermediate_bundle_file=self.intermediate_path,
            now=self.now,
            **options,
        )

    def test_good_response_and_safe_snapshot(self):
        result = self.inspect()
        self.assertEqual(result.status, "good")
        self.assertEqual(result.chain_length, 3)
        self.assertGreater(result.seconds_until_next_update, 0)
        self.assertTrue(result.next_update_utc.endswith("Z"))
        self.assertEqual(
            set(result.__dataclass_fields__),
            {
                "status", "chain_length", "produced_at_utc", "this_update_utc",
                "next_update_utc", "seconds_until_next_update",
            },
        )
        self.assertNotIn("synthetic", repr(result))

    def test_revoked_and_unknown_statuses(self):
        revoked = self.make_response(status=ocsp.OCSPCertStatus.REVOKED)
        unknown = self.make_response(status=ocsp.OCSPCertStatus.UNKNOWN)
        self.assertEqual(self.inspect(revoked).status, "revoked")
        self.assertEqual(self.inspect(unknown).status, "ocsp_unknown")

    def test_cert_id_mismatch_is_rejected(self):
        _, other = self.make_client(self.intermediate, self.intermediate_key, serial=7002)
        self.assertEqual(
            self.inspect(self.make_response(leaf=other)).status,
            "ocsp_cert_id_mismatch",
        )

    def test_response_freshness_is_enforced(self):
        expired = self.make_response(next_update=self.now - timedelta(seconds=1))
        future = self.make_response(
            this_update=self.now + timedelta(minutes=10),
            next_update=self.now + timedelta(hours=1),
        )
        old = self.make_response(
            this_update=self.now - timedelta(days=2),
            next_update=self.now + timedelta(hours=1),
        )
        long_lived = self.make_response(next_update=self.now + timedelta(days=2))
        self.assertEqual(self.inspect(expired).status, "ocsp_response_expired")
        self.assertEqual(self.inspect(future).status, "ocsp_not_yet_valid")
        self.assertEqual(
            self.inspect(old, max_response_age_seconds=3600).status,
            "ocsp_this_update_too_old",
        )
        self.assertEqual(
            self.inspect(long_lived, max_response_age_seconds=3600).status,
            "ocsp_validity_window_too_long",
        )

    def test_missing_next_update_is_rejected(self):
        response = self.make_response(next_update=None)
        self.assertEqual(self.inspect(response).status, "ocsp_next_update_missing")

    def test_delegated_responder_must_be_authorized(self):
        key, certificate = self.make_responder(
            self.intermediate, self.intermediate_key,
        )
        response = self.make_response(
            signer_key=key,
            signer_certificate=certificate,
        )
        self.assertEqual(self.inspect(response).status, "good")
        bad_key, bad_certificate = self.make_responder(
            self.intermediate, self.intermediate_key, ocsp_eku=False,
        )
        bad_response = self.make_response(
            signer_key=bad_key,
            signer_certificate=bad_certificate,
        )
        self.assertEqual(
            self.inspect(bad_response).status,
            "ocsp_responder_certificate_invalid",
        )

    def test_response_signature_is_verified(self):
        tampered = bytearray(self.make_response())
        tampered[-1] ^= 1
        self.assertEqual(
            self.inspect(bytes(tampered)).status,
            "ocsp_signature_invalid",
        )

    def test_nonce_requires_matching_request_context(self):
        response = self.make_response(nonce=b"synthetic-nonce")
        self.assertEqual(self.inspect(response).status, "ocsp_nonce_unverifiable")
        self.assertEqual(
            self.inspect(response, expected_nonce=b"wrong").status,
            "ocsp_nonce_mismatch",
        )
        self.assertEqual(
            self.inspect(response, expected_nonce=b"synthetic-nonce").status,
            "good",
        )

    def test_unsupported_critical_response_extension_is_rejected(self):
        response = self.make_response(critical_extension=True)
        self.assertEqual(
            self.inspect(response).status,
            "ocsp_critical_extension_unsupported",
        )

    def test_malformed_and_unsuccessful_responses_fail_closed(self):
        self.assertEqual(self.inspect(b"not-der").status, "ocsp_response_invalid")
        unsuccessful = ocsp.OCSPResponseBuilder.build_unsuccessful(
            ocsp.OCSPResponseStatus.UNAUTHORIZED,
        ).public_bytes(serialization.Encoding.DER)
        self.assertEqual(
            self.inspect(unsuccessful).status,
            "ocsp_response_unsuccessful",
        )

    def test_expiry_warning_and_configuration_bounds(self):
        soon = self.make_response(next_update=self.now + timedelta(seconds=60))
        self.assertEqual(
            self.inspect(soon, minimum_response_validity_seconds=120).status,
            "ocsp_expiring_soon",
        )
        with self.assertRaisesRegex(ValueError, "metrics_ocsp_max_age_invalid"):
            self.inspect(max_response_age_seconds=0)
        with self.assertRaisesRegex(ValueError, "metrics_ocsp_clock_skew_invalid"):
            self.inspect(clock_skew_seconds=9999)
        with self.assertRaisesRegex(ValueError, "metrics_ocsp_nonce_invalid"):
            self.inspect(expected_nonce="not-bytes")

    def test_invalid_chain_is_rejected_before_response_trust(self):
        _, wrong_root = self.make_ca("synthetic-wrong-root")
        wrong_trust = self.write_bundle("wrong-trust.pem", wrong_root)
        result = inspect_client_certificate_ocsp_response(
            self.client_path,
            wrong_trust,
            self.response_path,
            intermediate_bundle_file=self.intermediate_path,
            now=self.now,
        )
        self.assertEqual(result.status, "chain_invalid")


if __name__ == "__main__":
    unittest.main()
