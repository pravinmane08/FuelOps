# PostgreSQL ledger migration and concurrency v1 — synthetic reference

This is a focused PostgreSQL reference slice for the [stock](stock-api-v1.md)
and [shift lifecycle](shift-close-api-v1.md) workstreams. It does **not**
replace the SQLite WSGI store, integrate a production database, configure
credentials, or claim production readiness.

## Migration contract

`backend/postgres/migrations/0001_ledger.sql` creates scoped station,
movement, shift-open, shift-close and approval facts. The migration runner
records the SHA-256 checksum of each ordered SQL file in
`fuelops_schema_migration`, applies pending migrations transactionally,
and rejects a changed applied migration. The caller must select an isolated
schema before calling `apply_migrations`; the test harness creates and
drops a unique schema for each test.

All station writes take a transaction-scoped row lock on
`fuelops_station_scope`. The movement trigger checks the close boundary,
matching open shift/product and nonnegative stock after acquiring that lock.
The close trigger takes the same lock, checks the opening snapshot, and
computes the ledger and expected cash snapshots in the database. Facts are
append-only. Tenant/station/shift identifiers and idempotency keys are
scoped by database constraints; approval requires a close through a foreign
key. The migration is intentionally separate from the SQLite API. The [PostgreSQL dashboard read reference](postgres-read-v1.md) adds a separate read-only adapter and cursor migration.

The reference assumes PostgreSQL READ COMMITTED isolation and one connection
per worker. A station lock serializes writes across products; this favors
correctness over throughput. Production adoption requires a reviewed
transaction/retry policy (including deadlocks and serialization failures),
least-privilege roles, a trusted fixed search_path, migration rollout and
rollback policy, monitoring, and load testing. Do not expose these tables
directly to clients or treat database constraints as authentication.

## Synthetic verification

CI provisions an ephemeral PostgreSQL 16 service with synthetic test-only
credentials and installs the pinned psycopg driver. The tests cover:

- migration idempotence and checksum mismatch rejection;
- two independent connections proving close-first rejects a late dispense;
- dispense-first proving the close snapshot includes the committed movement;
- tenant scope reuse, append-only facts and approval ordering;
- invalid shift/product and insufficient stock rejection.

Run only against a disposable local test database:

    python -m pip install 'psycopg[binary]==3.2.3'

    export FUELOPS_POSTGRES_DSN='postgresql://fuelops_test:fuelops_test@localhost:5432/fuelops_test'
    python -m unittest discover -s backend -p 'test_*.py' -v

Without `FUELOPS_POSTGRES_DSN`, PostgreSQL tests are skipped; SQLite, web
and mobile tests remain independent. No real station data or production
credentials are used. The synthetic [PostgreSQL dashboard read reference](postgres-read-v1.md) covers scoped read integration and index eligibility. PostgreSQL deployment, representative query-plan baselines, operational logging, security review and UAT remain outstanding.
