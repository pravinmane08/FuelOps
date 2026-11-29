# PostgreSQL dashboard reads v1 — synthetic integration reference

This focused Backend / Security / QA / Platform slice implements the
PostgreSQL read integration left open by the
[ledger migration](postgres-ledger-v1.md) and
[authenticated dashboard read API](dashboard-read-api-v1.md). It is a
separate, read-only reference adapter, not a replacement for the SQLite
command API or a production database deployment.

## Contract

Apply the checksum-pinned migrations to an isolated synthetic schema.
`backend/postgres/migrations/0002_read_cursors.sql` adds stable identity
cursors and capture timestamps to lifecycle facts, plus the scoped
shift-open keyset index. Existing rows receive migration-time timestamps;
these are not reconstructed historical event times. Do not edit the applied
`0001` migration.

Compose `postgres.dashboard_read.application(connection)` inside the
[verified identity boundary](verified-identity-adapter-v1.md) and, where
needed, outside the [request telemetry wrapper](request-telemetry-v1.md).
The caller owns the connection and transaction lifecycle. Establish a
trusted principal before the adapter; never accept tenant or actor from
request headers or query parameters. Use a least-privilege read role and
a trusted fixed search_path. The adapter exposes only:

| Method | Path | Permission |
| --- | --- | --- |
| GET | `/v1/stations/{station}/stock/{product}` | `stock:read` |
| GET | `/v1/stations/{station}/movements?product={product}` | `stock:read` |
| GET | `/v1/stations/{station}/shifts?product={product}` | `stock:read` |

The principal supplies tenant, actor, role and allowed stations. Authorization
precedes query validation. The same strict bounded keyset query contract and
response shapes as the SQLite reference are used. Scope is applied in SQL
before `ORDER BY id LIMIT`; a cursor is a position, not an authorization
token. Movement and shift pages fetch one extra row to determine the next
cursor. A single joined shift query reads open, close and approval facts in
one PostgreSQL statement snapshot. No idempotency key, command, token or
caller-selected tenant is returned. The balance is independently aggregated
from scoped movements.

## Synthetic verification

The PostgreSQL CI service applies both migrations in a unique schema and
tests scoped balance, movement and lifecycle pages, cursor boundaries,
authorization, no-write behavior, and query-plan index eligibility. The
plan check uses `SET LOCAL enable_seqscan = off` only to prove the scoped
indexes are eligible on tiny fixtures; it is **not** a production planner
policy or a performance benchmark. Use representative synthetic volumes,
`EXPLAIN (ANALYZE, BUFFERS)`, and reviewed operational thresholds before
adoption.

```sh
python -m pip install 'psycopg[binary]==3.2.3'
export FUELOPS_POSTGRES_DSN='postgresql://fuelops_test:fuelops_test@localhost:5432/fuelops_test'
python -m unittest discover -s backend -p 'test_*.py' -v
```

Only the disposable CI database and synthetic fixtures are in scope.
Production migration rollout, read-role grants, transaction/retry policy,
query-plan baselines, gateway/session authentication, privacy/security review,
browser/device UAT, monitoring, backup and rollback remain outstanding.
No production connection, credentials, merge or deployment is part of this
slice.
