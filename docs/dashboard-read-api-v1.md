# Authenticated dashboard read API v1 — synthetic reference

This focused Backend / Web / Mobile / Security / QA slice addresses the
read-only integration and pagination boundary left open by the
[web dashboard](web-dashboard-v1.md) and [Expo viewer](expo-mobile-v1.md).
It does not connect either viewer to live data, replace their offline fixtures,
or claim production readiness.

## Contract

The SQLite reference composes as
\`dashboard_read_api.application(StockStore(connection))\` inside
[verified identity](verified-identity-adapter-v1.md) and outside
[request telemetry](request-telemetry-v1.md):

\`\`\`python
app = RequestTelemetry(
    VerifiedIdentityMiddleware(
        dashboard_read_api.application(StockStore(connection)),
        verifier, issuer, audience,
    ),
    emit=synthetic_event_sink,
)
\`\`\`

The PostgreSQL reference uses the same paths and verified principal:

\`\`\`python
app = RequestTelemetry(
    VerifiedIdentityMiddleware(
        postgres.dashboard_read.application(connection),
        verifier, issuer, audience,
    ),
    emit=synthetic_event_sink,
)
\`\`\`

The caller owns an idle psycopg connection with a trusted, isolated
\`search_path\`; apply the checksum-pinned migrations before serving requests.
The adapter never opens a connection and never accepts tenant or actor query
parameters. The principal supplies tenant, actor, role and allowed stations.

| Method | Path | Permission | Result |
| --- | --- | --- | --- |
| GET | /v1/stations/{station}/movements?product={product} | stock:read | 200 scoped movement facts |
| GET | /v1/stations/{station}/shifts?product={product} | stock:read | 200 scoped lifecycle snapshots |

The query requires exactly one \`product\` identifier. Optional \`after\` is a
nonnegative decimal fact ID (default 0), and \`limit\` is 1–100 (default 25).
Unknown or duplicate fields, malformed values and oversized queries return
400. Results are ordered by append-only fact ID, with a \`next_cursor\` only
when another page exists. Pass that value as \`after\` on the next request.
The cursor is a position, not an authorization token; every page rechecks
tenant, station, product and permission. Empty pages return 200 with an empty
\`items\` array and a null cursor.

\`\`\`json
{"tenant":"synthetic-tenant","station":"station-1","product":"diesel","limit":2,"items":[],"next_cursor":null}
\`\`\`

Movement items omit idempotency keys. Shift items contain the shift ID, state,
open, close and approval snapshots; absent later facts are null. The SQLite
shift page uses one read transaction. The PostgreSQL shift page uses one
bounded SQL statement with left joins, so all three lifecycle facts come from
one statement snapshot. PostgreSQL migration
\`0011_dashboard_read_cursor.sql\` adds a monotonic identity to shift-open facts
for keyset pagination and a composite
\`(tenant, station, product, id)\` index. The existing movement scope index
supports the matching movement query. Neither adapter writes, returns tokens
or accepts commands. The existing balance endpoint supplies the current
product balance separately; a client must not infer a complete balance from
a partial movement page.

## Verification

\`\`\`sh
python -m unittest discover -s backend -p 'test_*.py' -v
\`\`\`

Synthetic PostgreSQL tests use a unique disposable schema per test and cover
cross-tenant ID reuse, keyset page boundaries, joined OPEN/CLOSED/APPROVED
snapshots, authorization-before-validation, read-only behavior and query-plan
index availability. The PostgreSQL CI job provisions its own PostgreSQL 16
service and synthetic-only credentials. No production DSN or real station
facts are used.

Production work remains: trusted production session issuance and authenticated mobile loading, empty and error
states; production cursor UX and browser/device/accessibility/UAT testing; trusted
identity-provider and sink operations; privacy/security review, migration
rollout policy, operational monitoring and deployment configuration. No
production connection, credentials, merge or deployment is part of this slice.


## Synthetic web preview client

The opt-in `web/dashboard-api-preview.html` exercises the authenticated
balance, movement and shift reads through `web/dashboard-read-client.mjs`.
It uses same-origin session credentials, never accepts a browser Bearer token,
and validates tenant consistency, station/product scope, fact ordering and
bounded cursor responses. Movement and shift pages advance only with the
server-returned cursor. The UI provides loading, empty, 401, 403 and unavailable
states while preserving already-loaded pages when a later page fails.

For isolated browser/API contract testing,
`backend/postgres/dashboard_preview_host.py` serves an allowlisted set of
assets and permits only GET requests to the dashboard read routes. Its
injected session resolver is synthetic and test-only; it strips caller
Authorization, principal and cookie values before the existing verified
identity middleware receives the resolver-issued synthetic token. It is not
a production session issuer or deployment host. The original offline web
dashboard remains the default.

The web client is tested with injected fetch responses; the host is tested
against in-memory SQLite, synthetic identities and telemetry. Production
session issuance, trusted OIDC verification/key rotation, mobile API client
integration, real-host CSRF/session policy, operational monitoring,
accessibility/browser/device UAT, privacy/security review and deployment
configuration remain outstanding.
