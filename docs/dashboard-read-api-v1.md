# Authenticated dashboard read API v1 — synthetic reference

This focused Backend / Web / Mobile / Security / QA slice addresses the
read-only integration and pagination boundary left open by the web dashboard
and Expo viewer. It does not connect either viewer to live data, replace their
offline fixtures, or claim production readiness.

## Contract

The SQLite reference composes as
dashboard_read_api.application(StockStore(connection)) inside verified
identity and outside request telemetry:

    app = RequestTelemetry(
        VerifiedIdentityMiddleware(
            dashboard_read_api.application(StockStore(connection)),
            verifier, issuer, audience,
        ),
        emit=synthetic_event_sink,
    )

The PostgreSQL reference uses the same paths and verified principal:

    app = RequestTelemetry(
        VerifiedIdentityMiddleware(
            postgres.dashboard_read.application(connection),
            verifier, issuer, audience,
        ),
        emit=synthetic_event_sink,
    )

The caller owns an idle psycopg connection with a trusted, isolated
search_path; apply the checksum-pinned migrations before serving requests.
The adapter never opens a connection and never accepts tenant or actor query
parameters. The principal supplies tenant, actor, role and allowed stations.

| Method | Path | Permission | Result |
| --- | --- | --- | --- |
| GET | /v1/stations/{station}/movements?product={product} | stock:read | 200 scoped movement facts |
| GET | /v1/stations/{station}/shifts?product={product} | stock:read | 200 scoped lifecycle snapshots |
| GET | /v1/stations/{station}/stock/{product} | stock:read | 200 current product balance |

The query requires exactly one product identifier. Optional after is a
nonnegative decimal fact ID (default 0), and limit is 1–100 (default 25).
Unknown or duplicate fields, malformed values and oversized queries return
400. Results are ordered by append-only fact ID, with a next_cursor only
when another page exists. Pass that value as after on the next request.
The cursor is a position, not an authorization token; every page rechecks
tenant, station, product and permission. Empty pages return 200 with an empty
items array and a null cursor.

    {
      "tenant": "synthetic-tenant",
      "station": "station-1",
      "product": "diesel",
      "limit": 2,
      "items": [],
      "next_cursor": null
    }

Movement items omit idempotency keys. Shift items contain the shift ID, state,
open, close and approval snapshots; absent later facts are null. The SQLite
shift page uses one read transaction. The PostgreSQL shift page uses one
bounded SQL statement with left joins, so all three lifecycle facts come from
one statement snapshot. PostgreSQL migration
0011_dashboard_read_cursor.sql adds a monotonic identity to shift-open facts
for keyset pagination and a composite
(tenant, station, product, id) index. The existing movement scope index
supports the matching movement query. Neither adapter writes, returns tokens
or accepts commands. The existing balance endpoint supplies the current
product balance separately; a client must not infer a complete balance from
a partial movement page.

## Verification

    python -m unittest discover -s backend -p 'test_*.py' -v

Synthetic PostgreSQL tests use a unique disposable schema per test and cover
cross-tenant ID reuse, keyset page boundaries, joined OPEN/CLOSED/APPROVED
snapshots, authorization-before-validation, read-only behavior and query-plan
index availability. The PostgreSQL CI job provisions its own PostgreSQL 16
service and synthetic-only credentials. No production DSN or real station
facts are used.

## Synthetic web preview client

The opt-in web dashboard API preview uses same-origin session credentials,
never accepts a browser Bearer token, and validates tenant consistency,
station/product scope, fact ordering and bounded server cursors. Movement
and shift pages advance only with the server-returned cursor. The UI provides
loading, empty, 401, 403 and unavailable states while preserving already
loaded pages when a later page fails. The reference preview host uses an
injected synthetic session resolver and is not a production session issuer.

## Synthetic Expo mobile client

The Expo app keeps its offline synthetic viewer as the default. Its optional
authenticated API mode uses a native-injected short-lived access-token
provider, HTTPS-only requests, no token persistence, GET-only methods and
the shared response validators. It loads the current balance and the first
movement and shift pages, exposes empty/loading/authentication/authorization/
unavailable states, and advances each list using the server-returned cursor.
A failed later page leaves previously loaded facts visible. The runtime
stores only the client/provider callback in memory and supports explicit
disposal when the native session ends.

The native authentication SDK and production issuer are not included. The
sample app remains unconfigured for API access until a trusted native
provider is injected. The API client and UI contract tests use injected
synthetic responses and no real credentials or network calls.

## Remaining production work

Trusted production web/native session issuance, OIDC issuer configuration and
key rotation, secure cookie/CSRF and device-session policy, production
monitoring and retention, privacy/security and accounting review, full
browser/device/accessibility UAT, production backup retention and recovery
objectives, recurring restore rehearsals, and separately approved deployment
configuration remain outstanding. A loopback-only synthetic PostgreSQL
backup/restore drill now runs in CI; it does not validate production backup
storage, encryption-key recovery or point-in-time recovery. No production
connection, credentials, merge or deployment is part of this reference.
