import test from "node:test";
import assert from "node:assert/strict";
import { validateOidcDiscoveryMetadata } from "./oidc-discovery.mjs";

const issuer = "https://issuer.synthetic.invalid";
const allowedHosts = ["issuer.synthetic.invalid", "keys.synthetic.invalid"];

function validMetadata(overrides = {}) {
  return {
    issuer,
    authorization_endpoint: "https://issuer.synthetic.invalid/oauth2/authorize",
    token_endpoint: "https://issuer.synthetic.invalid/oauth2/token",
    jwks_uri: "https://keys.synthetic.invalid/.well-known/jwks.json",
    response_types_supported: ["code"],
    grant_types_supported: ["authorization_code"],
    token_endpoint_auth_methods_supported: ["none"],
    code_challenge_methods_supported: ["S256"],
    id_token_signing_alg_values_supported: ["RS256"],
    subject_types_supported: ["public"],
    scopes_supported: ["openid", "profile"],
    authorization_response_iss_parameter_supported: true,
    ...overrides,
  };
}

test("accepts pinned synthetic authorization-code discovery metadata", () => {
  const result = validateOidcDiscoveryMetadata({
    metadata: validMetadata(),
    expectedIssuer: issuer,
    allowedHosts,
  });
  assert.deepEqual(result, {
    issuer,
    authorizationEndpoint: "https://issuer.synthetic.invalid/oauth2/authorize",
    tokenEndpoint: "https://issuer.synthetic.invalid/oauth2/token",
    jwksUri: "https://keys.synthetic.invalid/.well-known/jwks.json",
    responseType: "code",
    grantType: "authorization_code",
    tokenEndpointAuthMethod: "none",
    codeChallengeMethod: "S256",
    idTokenSigningAlgorithm: "RS256",
    requireIssuerResponseParameter: true,
  });
  assert.equal(Object.isFrozen(result), true);
});

test("accepts other advertised response types while selecting code only", () => {
  const result = validateOidcDiscoveryMetadata({
    metadata: validMetadata({ response_types_supported: ["code", "code id_token"] }),
    expectedIssuer: issuer,
    allowedHosts,
  });
  assert.equal(result.responseType, "code");
});

test("rejects an issuer mismatch rather than trusting metadata issuer", () => {
  assert.throws(() => validateOidcDiscoveryMetadata({
    metadata: validMetadata({ issuer: "https://attacker.synthetic.invalid" }),
    expectedIssuer: issuer,
    allowedHosts,
  }), /invalid_oidc_discovery_metadata/);
});

test("rejects endpoints outside the exact DNS host allowlist", () => {
  assert.throws(() => validateOidcDiscoveryMetadata({
    metadata: validMetadata({
      token_endpoint: "https://attacker.synthetic.invalid/token",
    }),
    expectedIssuer: issuer,
    allowedHosts,
  }), /invalid_oidc_discovery_metadata/);
});

test("rejects insecure, credential-bearing, query, fragment and nonstandard-port endpoints", () => {
  const endpoints = [
    "http://issuer.synthetic.invalid/token",
    "https://user@issuer.synthetic.invalid/token",
    "https://issuer.synthetic.invalid:8443/token",
    "https://issuer.synthetic.invalid/token?next=https://attacker.invalid",
    "https://issuer.synthetic.invalid/token#fragment",
  ];
  for (const token_endpoint of endpoints) {
    assert.throws(() => validateOidcDiscoveryMetadata({
      metadata: validMetadata({ token_endpoint }),
      expectedIssuer: issuer,
      allowedHosts,
    }), /invalid_oidc_discovery_metadata/, token_endpoint);
  }
});

test("requires authorization code and authorization_code grant support", () => {
  for (const [field, value] of [
    ["response_types_supported", ["id_token"]],
    ["grant_types_supported", ["refresh_token"]],
  ]) {
    assert.throws(() => validateOidcDiscoveryMetadata({
      metadata: validMetadata({ [field]: value }),
      expectedIssuer: issuer,
      allowedHosts,
    }), /invalid_oidc_discovery_metadata/);
  }
});

test("requires public-client token endpoint authentication and S256 PKCE", () => {
  for (const [field, value] of [
    ["token_endpoint_auth_methods_supported", ["client_secret_basic"]],
    ["code_challenge_methods_supported", ["plain"]],
  ]) {
    assert.throws(() => validateOidcDiscoveryMetadata({
      metadata: validMetadata({ [field]: value }),
      expectedIssuer: issuer,
      allowedHosts,
    }), /invalid_oidc_discovery_metadata/);
  }
});

test("requires an algorithm supported by the synthetic RS256 verifier", () => {
  assert.throws(() => validateOidcDiscoveryMetadata({
    metadata: validMetadata({ id_token_signing_alg_values_supported: ["ES256"] }),
    expectedIssuer: issuer,
    allowedHosts,
  }), /invalid_oidc_discovery_metadata/);
});

test("requires OpenID scope, a supported subject type and issuer response parameter", () => {
  for (const overrides of [
    { scopes_supported: ["profile"] },
    { subject_types_supported: ["pairwise-unknown"] },
    { authorization_response_iss_parameter_supported: false },
    { authorization_response_iss_parameter_supported: undefined },
  ]) {
    assert.throws(() => validateOidcDiscoveryMetadata({
      metadata: validMetadata(overrides),
      expectedIssuer: issuer,
      allowedHosts,
    }), /invalid_oidc_discovery_metadata/);
  }
});

test("rejects wildcard, duplicate, uppercase and malformed allowlist entries", () => {
  for (const hosts of [
    ["*.synthetic.invalid"],
    ["issuer.synthetic.invalid", "issuer.synthetic.invalid"],
    ["Issuer.synthetic.invalid"],
    ["issuer.synthetic.invalid", "bad host"],
    [],
  ]) {
    assert.throws(() => validateOidcDiscoveryMetadata({
      metadata: validMetadata(),
      expectedIssuer: issuer,
      allowedHosts: hosts,
    }), /invalid_oidc_discovery_metadata/);
  }
});

test("rejects malformed metadata records and capability arrays", () => {
  for (const metadata of [
    null,
    [],
    "not-an-object",
    validMetadata({ response_types_supported: "code" }),
    validMetadata({ scopes_supported: ["openid", "openid"] }),
    validMetadata({ grant_types_supported: new Array(33).fill("authorization_code") }),
  ]) {
    assert.throws(() => validateOidcDiscoveryMetadata({
      metadata,
      expectedIssuer: issuer,
      allowedHosts,
    }), /invalid_oidc_discovery_metadata/);
  }
});

test("returns only the fixed endpoint and capability contract, not arbitrary metadata", () => {
  const result = validateOidcDiscoveryMetadata({
    metadata: validMetadata({
      private_provider_detail: "synthetic-secret-must-not-escape",
      registration_endpoint: "https://attacker.synthetic.invalid/register",
    }),
    expectedIssuer: issuer,
    allowedHosts,
  });
  assert.equal("private_provider_detail" in result, false);
  assert.equal("registration_endpoint" in result, false);
  assert.equal(Object.keys(result).length, 10);
});
