# Expo mobile v1 — synthetic offline and authenticated API reference

The Expo viewer remains offline and fixture-backed by default. Its optional
Authenticated API preview is a read-only integration slice for the existing
station-scoped dashboard endpoints. It is not a production mobile app, a
production identity provider, a deployment or a substitute for server-side
tenant/station authorization.

## Offline mode

- Station, product and shift selection with accessible radio controls and
  dependent selection reset on station/product changes.
- Scoped receipt, dispense and balance totals, movement facts, OPEN/CLOSED/
  APPROVED state, meter and ledger volume, cash and volume variance, and
  approval actor. OPEN shifts show "Not closed" rather than invented values.
- The same validated integer milli-litre/paise projection and synthetic
  fixture as the web viewer. Station B deliberately reuses IDs from station A.
- Fail-closed fixture validation and an unavailable state that displays no
  facts when validation fails. Offline mode makes no network requests.

## Authenticated API preview

The optional API mode uses mobile/dashboard-read-client.mjs and the shared
response validators in web/dashboard-read-client.mjs. It performs only:

- GET /v1/stations/{station}/stock/{product}
- GET /v1/stations/{station}/movements?product=...&after=...&limit=...
- GET /v1/stations/{station}/shifts?product=...&after=...&limit=...

The initial balance, movement and shift reads run together. Movement and shift
pages use the server-returned keyset cursor with a maximum page size of 100
(the screen requests 25). The native screen includes loading, empty, 401,
403, unavailable, retry and per-list load-more states. A failed later page
keeps already loaded facts visible. Cursor-page requests are explicitly aborted
when the app switches dashboard mode, changes station/product scope, or the
authenticated session is replaced/disposed. Aborted or late page responses
cannot append facts from the previous scope to the current screen. The shared validators enforce tenant
consistency, station/product scope, ordered fact IDs, shift lifecycle shape
and cursor progression. The client exposes no write methods and requires
HTTPS.

### Native authentication injection

The app does not ship an identity SDK, issuer, client secret or session
persistence. A native authentication bootstrap must configure the runtime
before rendering the app:

    import { configureMobileDashboard } from "./dashboard-runtime.mjs";

    const disposeDashboard = configureMobileDashboard({
      origin: "https://fuelops.synthetic.invalid",
      getAccessToken: ({ signal }) =>
        nativeAuthProvider.getFreshAccessToken({ signal }),
      subscribeConnectivity: (listener) =>
        nativeConnectivityProvider.subscribe(listener),
    });

The URL above is a reserved synthetic example, not a real service. The
nativeAuthProvider name represents an independently configured native OIDC
or session SDK; it is not included in this repository. Its callback must
return a fresh short-lived access-token string or throw. The client calls it
for every GET, never caches or persists the returned token, never places it
in a URL, and never logs it. It sends the token only in the Authorization
header over HTTPS. Missing or invalid sessions fail as a generic 401.

### Refresh-aware OIDC session adapter

For an SDK that exposes a verified session snapshot and a refresh operation,
use `mobile/oidc-session-provider.mjs` to adapt it to the dashboard callback:

    import { createOidcAccessTokenProvider } from "./oidc-session-provider.mjs";

    const getAccessToken = createOidcAccessTokenProvider({
      getSession: ({ signal }) => nativeOidc.getVerifiedSession({ signal }),
      refreshSession: ({ session, signal }) =>
        nativeOidc.refreshSession({ session, signal }),
    });
    const disposeDashboard = configureMobileDashboard({
      origin: "https://fuelops.synthetic.invalid",
      getAccessToken,
    });

The SDK adapter must return `{ sessionId, accessToken, expiresAtMs }`. The
session ID is an opaque, non-PII value stable for one signed-in session;
expiry is an absolute Unix timestamp in milliseconds. The SDK remains
responsible for validating issuer, audience, signature, nonce, token
revocation and authorization claims. This adapter does not decode JWTs or
treat unverified claims as identity.

The adapter refreshes when the access token has 60 seconds or less remaining,
coalesces concurrent refreshes for the same session, and allows one cancelled
request to stop waiting without cancelling another request's shared refresh.
A session-ID change aborts the previous refresh. A failed refresh starts a
five-second retry cooldown so repeated dashboard reads do not hammer an
unavailable issuer. Refresh or session-store outages fail closed with a
generic error; an expired token is never used as a fallback. The current
session snapshot is held in memory only; no token is written to disk or logged. The returned callback has
a `dispose()` method; the dashboard runtime invokes it when the runtime is
replaced or disposed, clearing its in-memory session and aborting refresh.
Create one provider per native app session and do not reuse it after disposal.

This is a deterministic session-adapter contract, not an installed OIDC
SDK, issuer configuration or device-keystore implementation. The separate
provider-neutral authorization-code/PKCE transaction contract is described
below; the synthetic tests use fake SDK callbacks only.

### Provider-neutral authorization-code / PKCE transaction

`mobile/oidc-pkce-bootstrap.mjs` now provides a provider-neutral transaction
boundary for a native SDK. It creates independent 32-byte state, nonce and
code-verifier values, derives an S256 challenge through an injected native
crypto adapter, and stores the verifier transaction through an injected
secure-store adapter before returning the authorization request. The verifier
is never included in the request object.

The callback must match the exact configured redirect scheme, host, port and
path. Duplicate or unknown parameters, state mismatch, and a mismatched
issuer response parameter fail closed. Transactions expire after five
minutes and are deleted before code exchange, so a callback cannot be replayed.
The trusted native exchange adapter receives the verifier and expected nonce,
must verify the ID-token signature, issuer, client audience and nonce, and
must attest those checks before this module returns a bounded in-memory
session. Provider error details, tokens and verifier material are not logged
or echoed. Disposal clears pending state and aborts an in-flight exchange.

This is a transaction contract only: it does not install an OIDC SDK, launch
the system browser, perform issuer discovery or token exchange, or implement
the native Keychain/Keystore and cryptographic adapters. See
`docs/oidc-pkce-bootstrap-v1.md` for the complete contract and remaining
production gates.


The provider-neutral discovery validator in `mobile/oidc-discovery.mjs`
checks a statically pinned issuer, exact HTTPS endpoint-host allowlist,
authorization-code/public-client support, S256 PKCE, RS256 ID-token signing,
and the authorization-response issuer parameter. It performs no fetch itself;
the trusted native integration must retrieve metadata from the configured
issuer and validate it before using any endpoint. When discovery is validated,
pass its `requireIssuerResponseParameter` flag to the PKCE bootstrap so the
callback must include the matching `iss` value.

The runtime stores only the configured client and provider callback in
memory. Replacing a registration or calling its disposer revokes that client,
aborts all outstanding reads and notifies subscribed screens. The Expo screen
then clears API facts and returns to its unconfigured state; a late response
from the ended session cannot repopulate the UI. The read client also races
token acquisition against cancellation, so a provider that resolves late
cannot trigger a request after sign-out. Call the returned disposer when the
authenticated app session ends. Do not put access tokens in Expo public
environment variables, app config, logs, URLs or AsyncStorage. The API remains
unconfigured in the sample app until a trusted native provider is injected;
the offline viewer continues to work without it.

### Connectivity transitions

The runtime accepts an optional `subscribeConnectivity(listener)` provider.
It must emit native reachability snapshots and return an unsubscribe function.
A NetInfo-style snapshot with `isConnected: false` or
`isInternetReachable: false` is offline; both values true is online; incomplete
or unknown values remain unknown. Without a provider, connectivity remains
unknown and existing explicit API/offline mode selection is unchanged.

An offline transition aborts every managed API read, prevents new requests,
and moves the API preview to an explicit offline state without showing stale
API facts. The offline synthetic viewer remains available. When connectivity
returns online while API mode is selected, the screen starts fresh GET reads;
it never replays a command or resumes a cursor write. The native provider owns
its own listener lifecycle and is removed when the dashboard runtime is
replaced or disposed.


### Native PKCE platform bindings

The app now bundles `mobile/native-oidc-platform.mjs` using SDK 52-compatible Expo modules: SecureStore for the single short-lived PKCE transaction (iOS Keychain / Android Keystore-backed storage), Crypto for random bytes and SHA-256, and WebBrowser for the system authentication session with an exact redirect. Discovery metadata is revalidated against the configured issuer and exact DNS-host allowlist before the browser opens. The verifier is never put in the authorization URL and the adapter does not persist access or refresh tokens.

This is a native platform binding, not a configured identity provider or complete OIDC SDK. `App.js` bundles the adapter but does not invoke it; no issuer, client, redirect scheme or token-exchange provider is configured. Provider-specific token exchange/ID-token verification, refresh-token rotation, logout/revocation, DNS/IP egress controls and device UAT remain outstanding.

## Run locally

Use Node 20+ and an Expo-compatible local simulator/device. From the repository
root:

    cd mobile
    npm install
    npm run start

The start script uses Expo offline mode. Install dependencies before going
offline; use the local simulator or an already configured Expo development
environment. Metro watches the sibling web directory so the mobile app imports
the exact shared fixture and projection; run Expo from mobile, not the
repository root. This is a local preview only, not a deployment or an
app-store build.

## Test

From the repository root:

    node --test mobile/*.test.mjs
    node --test web/*.test.mjs
    python -m unittest discover -s backend -p 'test_*.py' -v

The mobile contract tests use Node's built-in runner and injected synthetic
responses; they do not install Expo or launch a simulator in CI. They cover
scope transitions, access-token provider invocation, HTTPS enforcement,
generic auth failures, tenant isolation, cursor validation, runtime disposal,
and the offline/API screen contract, including session replacement, disposal,
in-flight cancellation, stale-client revocation, connectivity loss, request
abort, and fresh reads after reconnect. These are deterministic provider
contract tests, not Android/iOS radio or device tests. GitHub CI runs backend,
PostgreSQL, web, mobile and browser jobs separately.

## Remaining production work

- Reviewed native OIDC SDK/token exchange and ID-token verification; issuer, client, API audience, redirect registration, signing-key rotation and DNS/IP egress policy remain unconfigured.
- Provider-specific refresh-token rotation, logout/revocation, device-keystore lifecycle review and Android/iOS simulator and physical-device UAT.
- Production API origin, secure device/session lifecycle and certificate
  policy review.
- Native simulator/device builds and on-device verification of the injected
  connectivity provider, accessibility and full device UAT.
- Operational monitoring, privacy/security and accounting review.
- Separately approved production rollout and backup/restore procedures.

No production credentials, live station facts, production connection,
merge or deployment are part of this reference.

### Native platform bundle verification

The `mobile-export` GitHub Actions job installs the pinned Expo SDK major
and asks Metro/Expo to export separate Android and iOS JavaScript bundles
into the runner's temporary directory. It checks that each export contains
files. This catches platform-specific module resolution and bundling failures
in the shared web fixture/model imports before a review is approved.

This is a **bundle/export check only**. It does not compile signed APK/AAB or
IPA artifacts, launch an emulator/simulator, verify native radio behavior,
or replace physical-device/accessibility UAT. The workflow uses no EAS
credentials, signing keys, production API origin or live data. Export output
is temporary and is not published as an artifact or deployed.
