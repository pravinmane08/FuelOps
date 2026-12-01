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

## Bounded HTTPS JWKS source adapter (synthetic contract)

`backend/https_jwks_source.py` provides a fixed-configuration source callable
for `JwksVerifier`. The issuer URL, JWKS URI and exact DNS hostname allowlist
are supplied by trusted application configuration at process startup. No
token header, request parameter, discovery response or redirect can change
the destination.

The adapter:
- accepts HTTPS endpoints on port 443 only, with no user-info, query or fragment;
- requires both the configured issuer host and JWKS host to appear in an
  exact, non-wildcard allowlist;
- uses Python's default certificate-verifying TLS context with hostname
  checking, and a direct HTTPS connection (no proxy or cookie handling);
- performs one GET and rejects all redirects rather than following `Location`;
- sets a per-socket-operation timeout of at most five seconds and bounds
  the response size to at most 256 KiB;
- accepts only JSON/JWK-set content types and identity content encoding;
- rejects inconsistent lengths, invalid UTF-8/JSON, duplicate JSON object
  keys and non-object roots;
- closes the connection on success and every failure path, while returning
  only a generic `jwks_source_unavailable` error to callers.

Example composition (reserved synthetic values only):

```python
from https_jwks_source import HttpsJwksSource
from jwks_verifier import JwksVerifier

source = HttpsJwksSource(
    issuer="https://issuer.synthetic.invalid",
    jwks_uri="https://keys.synthetic.invalid/.well-known/jwks.json",
    allowed_hosts=(
        "issuer.synthetic.invalid",
        "keys.synthetic.invalid",
    ),
    timeout_seconds=2.0,
    max_response_bytes=65536,
)
verifier = JwksVerifier(
    source, "https://issuer.synthetic.invalid", "fuelops-synthetic",
)
```

The test suite injects a fake connection and never opens a network connection.
It covers TLS verification settings, fixed host/path selection, redirect
rejection, response type/size/encoding, duplicate JSON keys, transport failure
redaction, connection cleanup and configuration allowlisting.

This adapter does not perform OIDC discovery, choose an issuer, pin a
certificate, implement DNS/IP egress policy, or configure a real identity
provider. Production still requires issuer-specific reviewed configuration,
network egress controls, timeout/availability policy, rotation and outage
drills, native authorization-code/PKCE integration, security review and UAT.
Do not point the synthetic example at a real identity provider. No production
credentials, live station data, merge or deployment are part of this slice.
