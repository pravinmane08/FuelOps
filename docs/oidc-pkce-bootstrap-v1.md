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

## Verification and remaining work

`mobile/oidc-pkce-bootstrap.test.mjs` uses deterministic synthetic state,
nonce, verifier, callback URLs, storage and token-exchange responses. It
covers S256 request shape, secure verifier handling, exact redirect and
issuer checks, state mismatch, duplicate / unknown parameters, expiry,
provider errors, nonce-verification failure, one-time consumption, replay,
cancellation, disposal and secure-store failure. No real identity provider,
network, credential or station data is used.

Still required before any production use:

- Install and configure a reviewed native OIDC SDK and its system-browser
  authentication session.
- Bind the secure-store and cryptographic adapters to native Keychain /
  Keystore and platform crypto APIs.
- Configure issuer discovery, registered redirect URIs, client ID and API
  audience under security review.
- Implement provider-specific logout, revocation and refresh-token rotation.
- Complete Android/iOS simulator and physical-device UAT, accessibility,
  deep-link collision and app-resume testing.

This is a provider-neutral transaction contract only. It does not establish
production identity, device security, token revocation or deployment
readiness.
