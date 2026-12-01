# Native OIDC authorization-code / PKCE transaction v1 — synthetic contract

This document describes the provider-neutral transaction boundary in
`mobile/oidc-pkce-bootstrap.mjs`. It is a testable integration seam, not an
installed identity SDK, issuer configuration or production authentication
flow. The module performs no network requests and contains no provider URL,
client secret, token endpoint or credential.

## Contract

Create one bootstrap instance with:

- A statically configured HTTPS issuer, public-client ID and exact registered
  HTTPS or custom-scheme redirect URI. Issuer and redirect URI reject
  user-info, query and fragment components.
- A secure-store adapter with `getItem`, `setItem` and `deleteItem`.
  The native binding must use iOS Keychain / Android Keystore-backed storage,
  not AsyncStorage, logs or app configuration.
- A cryptographic random adapter that returns unpadded base64url strings
  generated from 32 random bytes, and a SHA-256 base64url adapter.
- A trusted native token-exchange adapter. It receives the configured issuer,
  client ID, redirect URI, authorization code, PKCE verifier, expected nonce
  and an abort signal.

`beginAuthorization()` creates independent state, nonce and code verifier
values. It stores the transaction in secure storage before returning an
authorization request with `response_type=code`, `scope=openid profile`,
`code_challenge_method=S256` and the SHA-256 code challenge. The verifier
is never included in the returned request.

The native browser / OIDC SDK must open the authorization request using the
system authentication session and the exact registered redirect URI.
`completeAuthorization(callbackUrl)` then:

- Requires the callback scheme, host, port and path to match the configured
  redirect URI exactly; fragments, duplicate parameters and unknown
  parameters are rejected.
- Requires a matching one-time state value. If an issuer response parameter
  is present, it must exactly match the configured issuer.
- Accepts only an authorization code or a provider error, never both.
  Provider error descriptions and URLs are ignored and never echoed.
- Expires transactions after five minutes and consumes the secure transaction
  before code exchange, preventing callback replay.
- Passes the verifier and expected nonce to the trusted exchange adapter.
  That adapter must perform the actual code exchange without a client secret,
  validate the ID-token signature, issuer, audience and nonce, and validate
  the access token for the configured FuelOps API before returning a session.
- Requires the adapter to attest the exact verified issuer and client audience
  plus `nonceVerified: true`. Only the bounded session shape
  `{ sessionId, accessToken, expiresAtMs }` is returned to the caller.

The returned session is an in-memory handoff to the existing
`createOidcAccessTokenProvider`; this module does not persist access or
refresh tokens. `cancelAuthorization()` clears a pending transaction.
`dispose()` clears it and aborts an in-flight exchange. Storage, crypto,
callback and exchange errors use fixed generic codes rather than provider
details.

## Pinned discovery metadata contract

`mobile/oidc-discovery.mjs` validates an already-retrieved discovery
document against an issuer and exact DNS-host allowlist supplied by trusted
startup configuration. It performs no network request and never chooses the
issuer or hosts from a callback, token, or discovery response.

The validator fails closed unless all of the following are true:

- The metadata issuer exactly equals the configured HTTPS issuer.
- Authorization, token, and JWKS endpoints use HTTPS on port 443, contain no
  user-info, query or fragment, and use an exact allowlisted DNS hostname.
- The provider explicitly supports the authorization-code response and grant,
  public-client token authentication method `none`, and PKCE `S256`.
- The provider advertises `RS256` ID-token signatures, an OIDC subject type,
  the `openid` scope, and
  `authorization_response_iss_parameter_supported: true`.

The returned frozen configuration contains only the three validated endpoint
URLs and fixed protocol choices. Arbitrary provider metadata, registration
URLs, error text, or other fields are not passed through.

Pass the returned issuer-response requirement into the PKCE transaction:

```js
const discovery = validateOidcDiscoveryMetadata({
  metadata: parsedDiscoveryDocument,
  expectedIssuer: configuredIssuer,
  allowedHosts: ["issuer.synthetic.invalid", "keys.synthetic.invalid"],
});
const bootstrap = createOidcPkceBootstrap({
  issuer: discovery.issuer,
  clientId,
  redirectUri,
  requireIssuerResponseParameter: discovery.requireIssuerResponseParameter,
  secureStore,
  randomBase64Url,
  sha256Base64Url,
  exchangeAuthorizationCode,
});
```

The bootstrap now requires the exact `iss` callback parameter when this
pinned discovery contract says the provider supports it. Existing pending
transactions created under a different requirement are rejected and cleared
rather than silently downgraded.

The discovery test suite uses synthetic metadata and reserved
`.synthetic.invalid` hosts only. A future native integration must retrieve
the well-known document from the statically configured issuer over a reviewed
HTTPS transport, validate it before using any advertised endpoint, and keep
DNS/IP egress restrictions in force. This module is a metadata validator,
not an OIDC SDK, discovery fetcher, network allowlist enforcement point, or
production issuer configuration.

## Native adapter example

The following shows the boundary only. The names are placeholders, not
installed packages or working provider configuration:

```js
const request = await bootstrap.beginAuthorization();
const callbackUrl = await nativeOidc.openAuthorization(request);
const session = await bootstrap.completeAuthorization(callbackUrl);
```

Wrap the platform secure store as `getItem` / `setItem` / `deleteItem`.
The random and digest functions must use native cryptographic APIs. The
exchange adapter must not set `nonceVerified` until the OIDC SDK has
cryptographically verified the ID token and compared its nonce to the
expected value supplied by this module.


## Expo native platform bindings

`mobile/native-oidc-platform.mjs` binds the SDK 52-compatible native modules:

- `expo-secure-store ~14.0.1` stores only the PKCE transaction key. iOS uses a dedicated Keychain service with `WHEN_UNLOCKED_THIS_DEVICE_ONLY`; Android uses Expo SecureStore's Keystore-backed encrypted storage. Other keys, oversized values and non-ASCII transaction payloads are rejected. Access and refresh tokens are not stored by this adapter.
- `expo-crypto ~14.0.2` supplies 32 cryptographically random bytes and SHA-256 digest output. The adapter converts both to unpadded base64url without Node crypto or `Math.random`.
- `expo-web-browser ~14.0.2` opens the validated authorization URL with `openAuthSessionAsync` and the exact redirect URI (iOS `ASWebAuthenticationSession`; Android Custom Tabs). Cancellation and browser failures become fixed generic errors.

Before opening the browser, the adapter re-validates discovery metadata through `validateOidcDiscoveryMetadata`, including the statically supplied exact DNS hostname allowlist and HTTPS endpoint policy. It constructs only the required authorization-code parameters; the PKCE verifier, client secret and tokens are never placed in the URL.

Example composition (placeholder values only):

```js
import { createOidcPkceBootstrap } from "./oidc-pkce-bootstrap.mjs";
import { nativeOidcPlatform } from "./native-oidc-platform.mjs";

const bootstrap = createOidcPkceBootstrap({
  issuer: configuredIssuer,
  clientId: configuredPublicClientId,
  redirectUri: registeredRedirectUri,
  requireIssuerResponseParameter: true,
  secureStore: nativeOidcPlatform.secureStore,
  randomBase64Url: nativeOidcPlatform.randomBase64Url,
  sha256Base64Url: nativeOidcPlatform.sha256Base64Url,
  exchangeAuthorizationCode: reviewedOidcSdk.exchangeAuthorizationCode,
});
const request = await bootstrap.beginAuthorization();
const callbackUrl = await nativeOidcPlatform.openAuthorizationSession({
  metadata: discoveryDocument,
  expectedIssuer: configuredIssuer,
  allowedHosts: configuredDiscoveryHosts,
  request,
});
const session = await bootstrap.completeAuthorization(callbackUrl);
```

The app bundles these adapters but does not invoke them: no issuer, client ID, redirect scheme or token-exchange provider is configured. The adapter does not fetch discovery metadata, pin DNS/IP egress, validate ID-token signatures or implement provider logout/revocation. Those remain explicit security gates.

## Verification and remaining work

`mobile/oidc-pkce-bootstrap.test.mjs` uses deterministic synthetic state,
nonce, verifier, callback URLs, storage and token-exchange responses. It
covers S256 request shape, secure verifier handling, exact redirect and
issuer checks, state mismatch, duplicate / unknown parameters, expiry,
provider errors, nonce-verification failure, one-time consumption, replay,
cancellation, disposal and secure-store failure. No real identity provider,
network, credential or station data is used.

Still required before any production use:

- Select and configure a reviewed native OIDC SDK/token-exchange adapter that cryptographically verifies ID-token signature, issuer, audience and nonce.
- Configure the issuer, public client, API audience and registered redirect URI under security review; enforce DNS/IP egress restrictions.
- Configure issuer discovery, registered redirect URIs, client ID and API
  audience under security review.
- Implement provider-specific logout, revocation and refresh-token rotation.
- Complete Android/iOS simulator and physical-device UAT, accessibility,
  deep-link collision and app-resume testing.

This is a provider-neutral transaction contract only. It does not establish
production identity, device security, token revocation or deployment
readiness.
