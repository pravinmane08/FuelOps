# Synthetic RS256/JWKS verifier v1

This focused Security / Backend reference implements the cryptographic verifier
contract from [the verified identity boundary](verified-identity-adapter-v1.md).
It is not a production identity-provider integration or a network client.

## Contract

`backend/jwks_verifier.py` accepts a trusted, injected JWKS source, configured
issuer and audience, and a bounded cache policy. The source returns a public
JWKS document; the verifier does not discover issuers, follow `jku`/`x5u` URLs,
or accept token-provided keys. It permits only RS256, a bounded `kid`, optional
JWT type, RSA signing keys of at least 2048 bits, and at most 32 unique keys.
Private JWK fields, unsupported algorithms, duplicate IDs and malformed
key sets fail closed. PyJWT verifies the signature, issuer, audience, expiry
and optional not-before claim before the existing middleware maps scope.

The cache has a bounded TTL and refresh cooldown. A previously unknown key ID
can refresh after the cooldown to support rotation. A failed refresh clears
the cache and returns a generic authentication failure; expired keys are never
used as an outage fallback. Repeated unknown IDs and outages are throttled.
No token, key material or provider error is returned to callers.

The tests generate ephemeral RSA keys in memory, sign synthetic claims, and
exercise signature/algorithm confusion, header injection, issuer/audience/time,
key rotation, outage, cache expiry, malformed JWKS, scope and generic errors.
They do not use real credentials, station data, network calls or a production
identity provider.

## Verification

From the repository root:

    python -m pip install -r backend/requirements-identity.txt
    python -m unittest discover -s backend -p 'test_*.py' -v

The backend and PostgreSQL CI jobs install the pinned verifier dependencies.
The web and mobile jobs remain independent. The existing middleware still
checks tenant, station and role claims after cryptographic verification.

Production adoption requires a trusted HTTPS JWKS source with certificate
validation, issuer-specific discovery/configuration, fetch timeouts and
availability policy, key rotation/outage drills, secret-safe operational
logging, security review and UAT. Do not connect production credentials or
real station data. No deployment or merge is part of this reference.
