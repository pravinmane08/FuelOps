# Authenticated dashboard read API v1 — synthetic reference

This focused Backend / Web / Mobile / Security / QA slice addresses the
read-only integration and pagination boundary left open by the
[web dashboard](web-dashboard-v1.md) and [Expo viewer](expo-mobile-v1.md).
It does not connect either viewer to live data, replace their offline fixtures,
or claim production readiness.

## Contract

Compose `dashboard_read_api.application(StockStore(connection))` inside
[verified identity](verified-identity-adapter-v1.md) and outside the
[request telemetry](request-telemetry-v1.md) wrapper:

```python
app = RequestTelemetry(
    VerifiedIdentityMiddleware(
        dashboard_read_api.application(StockStore(connection)),
        verifier, issuer, audience,
    ),
    emit=synthetic_event_sink,
)
```

| Method | Path | Permission | Result |
| --- | --- | --- | --- |
| GET | /v1/stations/{station}/movements?product={product} | stock:read | 200 scoped movement facts |
| GET | /v1/stations/{station}/shifts?product={product} | stock:read | 200 scoped lifecycle snapshots |

The existing `POST .../movements`, `GET .../stock/{product}`, shift
commands and individual shift reads are preserved. The verified principal
supplies tenant, actor, role and allowed stations; the query cannot select
a tenant or actor. A missing principal is 401 and an unauthorized station or
role is 403. Authorization happens before query validation. Identity headers
and preexisting principals cannot override verified claims.

The query requires exactly one `product` identifier. Optional `after` is a
nonnegative decimal fact ID (default 0), and `limit` is 1–100 (default 25).
Unknown or duplicate fields, malformed values and oversized queries return
400. Results are ordered by append-only fact ID, with a `next_cursor` only
when another page exists. Pass that value as `after` on the next request.
The cursor is a position, not an authorization token; every page rechecks
tenant, station, product and permission. Empty pages return 200 with an empty
`items` array and a null cursor.

```json
{"tenant":"synthetic-tenant","station":"station-1","product":"diesel","limit":2,"items":[],"next_cursor":null}
``

Movement items use the existing stock fact representation (no idempotency
key). Shift items contain the shift ID, state, open, close and approval
snapshots; absent later facts are null. The shift page reads its append-only
facts in one SQLite read transaction. The movement page is a single scoped
query. Neither endpoint writes, returns tokens or accepts commands. The
existing balance endpoint supplies the current product balance separately;
a client must not infer a complete balance from a partial movement page.

## Verification

```sh
python -m unittest discover -s backend -p 'test_*.py' -v
```

Synthetic tests cover viewer reads, scoped keyset pages with reused IDs across
tenants, product filtering, lifecycle snapshots, invalid query bounds,
authentication/authorization, command compatibility, read-only behavior and
secret-safe telemetry. Tests use in-memory SQLite and synthetic claims only.

Production work remains: authenticated web/mobile loading, empty and error
states; cursor UX and browser/device/accessibility/UAT testing; PostgreSQL
read integration and query plans; trusted identity-provider and sink
operations; privacy/security review and deployment configuration. No
production connection, credentials, merge or deployment is part of this slice.
