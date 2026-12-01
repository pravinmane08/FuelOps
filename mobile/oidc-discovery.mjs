const MAX_ALLOWED_HOSTS = 8;
const MAX_CAPABILITY_VALUES = 32;
const DNS_LABEL = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const IPV4 = /^(?:\d{1,3}\.){3}\d{1,3}$/;

function fail() {
  throw new TypeError("invalid_oidc_discovery_metadata");
}

function ownValue(record, key) {
  const descriptor = Object.getOwnPropertyDescriptor(record, key);
  return descriptor && Object.prototype.hasOwnProperty.call(descriptor, "value")
    ? descriptor.value
    : undefined;
}

function safeText(value, maximum = 2048) {
  return typeof value === "string" && value.length > 0 && value.length <= maximum &&
    value.trim() === value && !/[\u0000-\u0020\u007f]/.test(value);
}

function validDnsHostname(value) {
  return typeof value === "string" && value.length <= 253 && value.includes(".") &&
    !value.endsWith(".") && !IPV4.test(value) &&
    value.split(".").every(label => DNS_LABEL.test(label));
}

function normalizeAllowedHosts(value) {
  if (!Array.isArray(value) || value.length < 1 || value.length > MAX_ALLOWED_HOSTS) fail();
  const hosts = new Set();
  for (const host of value) {
    if (!validDnsHostname(host) || host !== host.toLowerCase() || hosts.has(host)) fail();
    hosts.add(host);
  }
  return hosts;
}

function validateHttpsEndpoint(value, allowedHosts) {
  if (!safeText(value)) fail();
  let parsed;
  try { parsed = new URL(value); } catch { fail(); }
  const hostname = parsed.hostname.toLowerCase();
  if (parsed.protocol !== "https:" || !validDnsHostname(hostname) ||
      !allowedHosts.has(hostname) || parsed.username || parsed.password ||
      parsed.search || parsed.hash || (parsed.port && parsed.port !== "443")) {
    fail();
  }
  return value;
}

function stringSet(record, key, allowResponseTypeCombinations = false) {
  const value = ownValue(record, key);
  if (!Array.isArray(value) || value.length < 1 || value.length > MAX_CAPABILITY_VALUES) fail();
  const result = new Set();
  for (const item of value) {
    const valid = typeof item === "string" && item.length > 0 && item.length <= 128 &&
      item.trim() === item && !/[\\u0000-\\u001f\\u007f]/.test(item) &&
      (allowResponseTypeCombinations
        ? /^[A-Za-z0-9._-]+(?: [A-Za-z0-9._-]+)*$/.test(item)
        : /^[A-Za-z0-9._-]+$/.test(item));
    if (!valid || result.has(item)) fail();
    result.add(item);
  }
  return result;
}

/**
 * Validate already-retrieved OIDC discovery metadata against startup-pinned
 * issuer and exact endpoint DNS hosts. This function performs no network I/O.
 */
export function validateOidcDiscoveryMetadata({
  metadata,
  expectedIssuer,
  allowedHosts,
} = {}) {
  if (!metadata || typeof metadata !== "object" || Array.isArray(metadata) ||
      (Object.getPrototypeOf(metadata) !== Object.prototype &&
       Object.getPrototypeOf(metadata) !== null)) {
    fail();
  }

  const hosts = normalizeAllowedHosts(allowedHosts);
  const issuer = validateHttpsEndpoint(expectedIssuer, hosts);
  if (ownValue(metadata, "issuer") !== issuer) fail();

  const authorizationEndpoint = validateHttpsEndpoint(
    ownValue(metadata, "authorization_endpoint"), hosts,
  );
  const tokenEndpoint = validateHttpsEndpoint(ownValue(metadata, "token_endpoint"), hosts);
  const jwksUri = validateHttpsEndpoint(ownValue(metadata, "jwks_uri"), hosts);

  const responseTypes = stringSet(metadata, "response_types_supported", true);
  const grantTypes = stringSet(metadata, "grant_types_supported");
  const tokenAuthMethods = stringSet(metadata, "token_endpoint_auth_methods_supported");
  const challengeMethods = stringSet(metadata, "code_challenge_methods_supported");
  const signingAlgorithms = stringSet(metadata, "id_token_signing_alg_values_supported");
  const subjectTypes = stringSet(metadata, "subject_types_supported");
  const scopes = stringSet(metadata, "scopes_supported");

  if (!responseTypes.has("code") ||
      !grantTypes.has("authorization_code") ||
      !tokenAuthMethods.has("none") ||
      !challengeMethods.has("S256") ||
      !signingAlgorithms.has("RS256") ||
      !(subjectTypes.has("public") || subjectTypes.has("pairwise")) ||
      !scopes.has("openid") ||
      ownValue(metadata, "authorization_response_iss_parameter_supported") !== true) {
    fail();
  }

  return Object.freeze({
    issuer,
    authorizationEndpoint,
    tokenEndpoint,
    jwksUri,
    responseType: "code",
    grantType: "authorization_code",
    tokenEndpointAuthMethod: "none",
    codeChallengeMethod: "S256",
    idTokenSigningAlgorithm: "RS256",
    requireIssuerResponseParameter: true,
  });
}
