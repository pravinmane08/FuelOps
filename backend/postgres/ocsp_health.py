"""Offline, bounded OCSP response inspection for the mTLS metrics client.

This module consumes a caller-supplied DER response. It performs no DNS,
HTTP, LDAP, AIA or OCSP-responder network access and never schedules refresh.
"""
from dataclasses import dataclass
from datetime import timedelta
import hmac

from cryptography import x509
from cryptography.x509 import ocsp
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, ed448, padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, SignatureAlgorithmOID
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm

from postgres.certificate_health import (
    CertificateInspectionError,
    _bounded_integer,
    _chain_public_key_is_strong,
    _client_chain_options,
    _has_unsupported_critical_extension,
    _load_chain_certificate_bundle,
    _load_chain_leaf_certificate,
    _read_bounded_public_file,
    _verify_client_certificate_chain_objects,
    _utc_text,
)

_MAX_OCSP_RESPONSE_BYTES = 1024 * 1024
_MAX_OCSP_RESPONSE_AGE_SECONDS = 7 * 24 * 60 * 60
_MAX_OCSP_CLOCK_SKEW_SECONDS = 10 * 60
_MAX_OCSP_WARNING_SECONDS = 7 * 24 * 60 * 60
_OCSP_CERT_ID_HASHES = (hashes.SHA1, hashes.SHA256, hashes.SHA384, hashes.SHA512)
_OCSP_SIGNATURE_HASHES = (hashes.SHA256, hashes.SHA384, hashes.SHA512)


@dataclass(frozen=True)
class ClientCertificateOCSPHealthSnapshot:
    """Low-cardinality OCSP result; contains no certificate identity material."""

    status: str
    chain_length: int
    produced_at_utc: str
    this_update_utc: str
    next_update_utc: str
    seconds_until_next_update: int


def _verify_certificate_signature(certificate, issuer):
    try:
        public_key = issuer.public_key()
        parameters = certificate.signature_algorithm_parameters
        if isinstance(public_key, rsa.RSAPublicKey):
            if not isinstance(parameters, padding.AsymmetricPadding):
                return False
            public_key.verify(
                certificate.signature,
                certificate.tbs_certificate_bytes,
                parameters,
                certificate.signature_hash_algorithm,
            )
        elif isinstance(public_key, ec.EllipticCurvePublicKey):
            if not isinstance(parameters, ec.ECDSA):
                return False
            public_key.verify(
                certificate.signature,
                certificate.tbs_certificate_bytes,
                parameters,
            )
        elif isinstance(public_key, (ed25519.Ed25519PublicKey, ed448.Ed448PublicKey)):
            public_key.verify(certificate.signature, certificate.tbs_certificate_bytes)
        else:
            return False
    except (InvalidSignature, UnsupportedAlgorithm, TypeError, ValueError):
        return False
    return True


def _verify_ocsp_signature(response, signer):
    try:
        public_key = signer.public_key()
        algorithm = response.signature_hash_algorithm
        oid = response.signature_algorithm_oid
        if isinstance(public_key, rsa.RSAPublicKey) and oid in {
            SignatureAlgorithmOID.RSA_WITH_SHA256,
            SignatureAlgorithmOID.RSA_WITH_SHA384,
            SignatureAlgorithmOID.RSA_WITH_SHA512,
        } and isinstance(algorithm, _OCSP_SIGNATURE_HASHES):
            public_key.verify(
                response.signature,
                response.tbs_response_bytes,
                padding.PKCS1v15(),
                algorithm,
            )
        elif isinstance(public_key, ec.EllipticCurvePublicKey) and oid in {
            SignatureAlgorithmOID.ECDSA_WITH_SHA256,
            SignatureAlgorithmOID.ECDSA_WITH_SHA384,
            SignatureAlgorithmOID.ECDSA_WITH_SHA512,
        } and isinstance(algorithm, _OCSP_SIGNATURE_HASHES):
            public_key.verify(
                response.signature,
                response.tbs_response_bytes,
                ec.ECDSA(algorithm),
            )
        elif (
            isinstance(public_key, ed25519.Ed25519PublicKey)
            and oid == SignatureAlgorithmOID.ED25519
            and algorithm is None
        ):
            public_key.verify(response.signature, response.tbs_response_bytes)
        elif (
            isinstance(public_key, ed448.Ed448PublicKey)
            and oid == SignatureAlgorithmOID.ED448
            and algorithm is None
        ):
            public_key.verify(response.signature, response.tbs_response_bytes)
        else:
            return False
    except (InvalidSignature, UnsupportedAlgorithm, TypeError, ValueError):
        return False
    return True


def _responder_matches(response, certificate):
    try:
        responder_name = response.responder_name
        responder_key_hash = response.responder_key_hash
        if (responder_name is None) == (responder_key_hash is None):
            return False
        if responder_name is not None:
            return responder_name == certificate.subject
        expected_key_hash = x509.SubjectKeyIdentifier.from_public_key(
            certificate.public_key(),
        ).digest
        return hmac.compare_digest(responder_key_hash, expected_key_hash)
    except (UnsupportedAlgorithm, TypeError, ValueError):
        return False


def _validate_delegated_responder(responder, issuer, current, minimum_rsa_bits):
    if responder.issuer != issuer.subject:
        return False
    if current < responder.not_valid_before_utc or current >= responder.not_valid_after_utc:
        return False
    if _has_unsupported_critical_extension(responder.extensions):
        return False

    try:
        constraints = responder.extensions.get_extension_for_class(
            x509.BasicConstraints,
        ).value
        extended_usage = responder.extensions.get_extension_for_class(
            x509.ExtendedKeyUsage,
        ).value
        key_usage = responder.extensions.get_extension_for_class(
            x509.KeyUsage,
        ).value
    except x509.ExtensionNotFound:
        return False

    if constraints.ca or ExtendedKeyUsageOID.OCSP_SIGNING not in extended_usage:
        return False
    if not key_usage.digital_signature:
        return False
    if not _chain_public_key_is_strong(responder.public_key(), minimum_rsa_bits):
        return False

    try:
        authority_key_id = responder.extensions.get_extension_for_class(
            x509.AuthorityKeyIdentifier,
        ).value
    except x509.ExtensionNotFound:
        authority_key_id = None
    if authority_key_id is not None and authority_key_id.authority_cert_serial_number is not None:
        if authority_key_id.authority_cert_serial_number != issuer.serial_number:
            return False
    if authority_key_id is not None and authority_key_id.authority_cert_issuer is not None:
        if x509.DirectoryName(issuer.issuer) not in authority_key_id.authority_cert_issuer:
            return False
    if authority_key_id is not None and authority_key_id.key_identifier is not None:
        try:
            issuer_key_id = issuer.extensions.get_extension_for_class(
                x509.SubjectKeyIdentifier,
            ).value.digest
        except x509.ExtensionNotFound:
            issuer_key_id = x509.SubjectKeyIdentifier.from_public_key(
                issuer.public_key(),
            ).digest
        if not hmac.compare_digest(authority_key_id.key_identifier, issuer_key_id):
            return False

    return _verify_certificate_signature(responder, issuer)


def inspect_client_certificate_ocsp_response(
    client_certificate_file,
    trust_bundle_file,
    ocsp_response_file,
    *,
    intermediate_bundle_file=None,
    now=None,
    max_chain_depth=5,
    minimum_rsa_bits=2048,
    max_response_age_seconds=24 * 60 * 60,
    minimum_response_validity_seconds=300,
    clock_skew_seconds=300,
    expected_nonce=None,
):
    """Validate one caller-supplied OCSP response for a verified client leaf.

    The leaf's offline PKIX client-auth path is validated first. This single
    OCSP response must identify the leaf and its immediate issuer. A response
    may be signed by that issuer or by one directly issued delegated responder
    certificate with id-kp-OCSPSigning and digitalSignature usage. The response
    signature, CertID, responder identity, status and freshness are checked.

    expected_nonce is optional request context. If the response contains an
    OCSP nonce but no expected nonce is supplied, the result is not trusted.
    SHA-1 is accepted only for the OCSP CertID issuer hashes; response
    signatures require SHA-256/384/512 (RSA PKCS#1 v1.5 or ECDSA) or EdDSA.
    RSA-PSS OCSP response signatures are deliberately unsupported because the
    pinned OCSP response API does not expose their parameters.

    This function reads only bounded public PEM/DER files. It performs no
    network retrieval, responder discovery, automatic refresh, CRL retrieval,
    scheduler startup, listener gating or trust mutation. The existing full
    chain CRL inspector remains the revocation check for intermediate CAs.
    """
    current = _client_chain_options(now, max_chain_depth, minimum_rsa_bits)
    max_age = _bounded_integer(
        max_response_age_seconds,
        maximum=_MAX_OCSP_RESPONSE_AGE_SECONDS,
        code="metrics_ocsp_max_age_invalid",
    )
    if max_age < 1:
        raise ValueError("metrics_ocsp_max_age_invalid")
    minimum = _bounded_integer(
        minimum_response_validity_seconds,
        maximum=_MAX_OCSP_WARNING_SECONDS,
        code="metrics_ocsp_warning_window_invalid",
    )
    skew = _bounded_integer(
        clock_skew_seconds,
        maximum=_MAX_OCSP_CLOCK_SKEW_SECONDS,
        code="metrics_ocsp_clock_skew_invalid",
    )
    if expected_nonce is not None and (
        not isinstance(expected_nonce, bytes) or not (1 <= len(expected_nonce) <= 32)
    ):
        raise ValueError("metrics_ocsp_nonce_invalid")

    try:
        leaf = _load_chain_leaf_certificate(client_certificate_file)
        anchors = _load_chain_certificate_bundle(trust_bundle_file)
        intermediates = _load_chain_certificate_bundle(
            intermediate_bundle_file,
            allow_none=True,
        )
        path_status, chain = _verify_client_certificate_chain_objects(
            leaf,
            anchors,
            intermediates,
            current,
            max_chain_depth,
            minimum_rsa_bits,
        )
    except CertificateInspectionError:
        raise CertificateInspectionError(
            "metrics_client_ocsp_inspection_failed",
        ) from None

    def snapshot(status, response=None):
        if response is None or not chain:
            return ClientCertificateOCSPHealthSnapshot(
                status, len(chain), "", "", "", 0,
            )
        produced = response.produced_at_utc
        this_update = response.this_update_utc
        next_update = response.next_update_utc
        return ClientCertificateOCSPHealthSnapshot(
            status,
            len(chain),
            _utc_text(produced),
            _utc_text(this_update),
            _utc_text(next_update) if next_update is not None else "",
            int((next_update - current).total_seconds()) if next_update is not None else 0,
        )

    if path_status != "valid":
        return snapshot(path_status)

    response_data = _read_bounded_public_file(
        ocsp_response_file,
        _MAX_OCSP_RESPONSE_BYTES,
        "metrics_client_ocsp_inspection_failed",
    )
    try:
        response = ocsp.load_der_ocsp_response(response_data)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        return snapshot("ocsp_response_invalid")
    if response.response_status != ocsp.OCSPResponseStatus.SUCCESSFUL:
        return snapshot("ocsp_response_unsuccessful")

    try:
        if (
            _has_unsupported_critical_extension(response.extensions)
            or _has_unsupported_critical_extension(response.single_extensions)
        ):
            return snapshot("ocsp_critical_extension_unsupported", response)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        return snapshot("ocsp_response_invalid", response)

    issuer = chain[1]
    try:
        cert_id_hash = response.hash_algorithm
        if not isinstance(cert_id_hash, _OCSP_CERT_ID_HASHES):
            return snapshot("ocsp_cert_id_algorithm_unsupported", response)
        expected_cert_id = (
            ocsp.OCSPRequestBuilder()
            .add_certificate(leaf, issuer, cert_id_hash)
            .build()
        )
        if (
            response.serial_number != leaf.serial_number
            or not hmac.compare_digest(
                response.issuer_name_hash,
                expected_cert_id.issuer_name_hash,
            )
            or not hmac.compare_digest(
                response.issuer_key_hash,
                expected_cert_id.issuer_key_hash,
            )
        ):
            return snapshot("ocsp_cert_id_mismatch", response)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        return snapshot("ocsp_cert_id_invalid", response)

    try:
        nonce_extension = response.extensions.get_extension_for_class(
            x509.OCSPNonce,
        ).value.nonce
    except x509.ExtensionNotFound:
        nonce_extension = None
    except (TypeError, ValueError, UnsupportedAlgorithm):
        return snapshot("ocsp_response_invalid", response)
    if expected_nonce is None:
        if nonce_extension is not None:
            return snapshot("ocsp_nonce_unverifiable", response)
    elif nonce_extension is None or not hmac.compare_digest(
        nonce_extension,
        expected_nonce,
    ):
        return snapshot("ocsp_nonce_mismatch", response)

    produced = response.produced_at_utc
    this_update = response.this_update_utc
    next_update = response.next_update_utc
    skew_delta = timedelta(seconds=skew)
    if next_update is None:
        return snapshot("ocsp_next_update_missing", response)
    if next_update <= this_update:
        return snapshot("ocsp_validity_invalid", response)
    if produced > current + skew_delta or this_update > current + skew_delta:
        return snapshot("ocsp_not_yet_valid", response)
    if produced + skew_delta < this_update:
        return snapshot("ocsp_produced_before_this_update", response)
    if produced < current - timedelta(seconds=max_age):
        return snapshot("ocsp_response_too_old", response)
    if this_update < current - timedelta(seconds=max_age):
        return snapshot("ocsp_this_update_too_old", response)
    if (next_update - this_update).total_seconds() > max_age:
        return snapshot("ocsp_validity_window_too_long", response)
    if next_update <= current:
        return snapshot("ocsp_response_expired", response)

    responder_certificates = tuple(response.certificates or ())
    if _responder_matches(response, issuer):
        if responder_certificates:
            return snapshot("ocsp_responder_ambiguous", response)
        signer = issuer
    else:
        if len(responder_certificates) != 1:
            return snapshot("ocsp_responder_untrusted", response)
        signer = responder_certificates[0]
        if not _responder_matches(response, signer):
            return snapshot("ocsp_responder_untrusted", response)
        if not _validate_delegated_responder(
            signer,
            issuer,
            current,
            minimum_rsa_bits,
        ):
            return snapshot("ocsp_responder_certificate_invalid", response)

    if not _verify_ocsp_signature(response, signer):
        return snapshot("ocsp_signature_invalid", response)

    if response.certificate_status == ocsp.OCSPCertStatus.REVOKED:
        revocation_time = response.revocation_time_utc
        if revocation_time is not None and revocation_time > current + skew_delta:
            return snapshot("ocsp_revocation_time_invalid", response)
        return snapshot("revoked", response)
    if response.certificate_status == ocsp.OCSPCertStatus.UNKNOWN:
        return snapshot("ocsp_unknown", response)
    if response.certificate_status != ocsp.OCSPCertStatus.GOOD:
        return snapshot("ocsp_status_unsupported", response)

    remaining = int((next_update - current).total_seconds())
    if remaining <= minimum:
        return snapshot("ocsp_expiring_soon", response)
    return snapshot("good", response)
