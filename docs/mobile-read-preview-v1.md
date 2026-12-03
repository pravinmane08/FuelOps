# Expo mobile read preview v1 — synthetic integration reference

This focused Mobile / Backend / Security / QA slice consumes the
[authenticated dashboard read contract](dashboard-read-api-v1.md). It is an
opt-in preview alongside the [offline fixture viewer](expo-mobile-v1.md), not
a replacement for it, a production mobile client or a deployment.

## Contract

The preview uses an injected in-memory synthetic transport and the shared
validated fixture. It never contacts a network, obtains or stores a token,
accepts a tenant/actor selector, issues commands or infers balance from a
partial movement page. The transport uses a reserved synthetic HTTPS origin
only to exercise the native read client's URL contract.

The client issues bounded GETs for the scoped balance, movement page and
shift page. It rejects redirects, non-JSON responses, malformed scope,
out-of-order fact IDs, inconsistent cursors, invalid fixed-point values and
invalid lifecycle snapshots. The three responses must agree on tenant,
station and product before any facts are displayed. The native UI clears facts
on loading, authentication, authorization or schema/transport failure;
aborts stale requests on scope/page changes; and keeps independent movement
and shift cursor history. Station B deliberately reuses fact IDs from station
A to exercise scope isolation. OPEN shifts show "Not closed".

The injected transport is a boundary, not an authentication implementation.
A future native session/gateway must supply an explicitly reviewed trusted
transport, secure credential lifecycle, TLS and origin policy, authorization
and privacy controls. Do not substitute browser cookies, persist tokens in
the app, or point this synthetic preview at production data.

## Run and verify

Use the local Expo setup in [the mobile guide](expo-mobile-v1.md), then choose
"Open synthetic read preview" in the offline viewer. The preview uses a page
size of one to make independent previous/next controls visible.

    node --test mobile/*.test.mjs
    node --test web/*.test.mjs
    python -m unittest discover -s backend -p 'test_*.py' -v

Synthetic Node contracts cover scoped balance and pagination, reused IDs,
fixed-point and lifecycle validation, cross-response tenant mismatch,
authentication/authorization/error classification, cursor history and the
accessible fail-closed UI contract. CI does not install Expo, launch a
simulator/device, contact a live API or test a production identity provider.

Outstanding gates include native build/device/accessibility/UAT testing,
trusted session and gateway design, PostgreSQL integration, operational
logging, privacy/security review and deployment configuration. No production
connection, credentials, merge or deployment is part of this slice.
