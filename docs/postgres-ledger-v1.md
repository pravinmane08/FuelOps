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
key. The migration is intentionally separate from the SQLite API.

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
credentials are used. Native API integration, PostgreSQL deployment,
operational logging, security review and UAT remain outstanding.

## Transaction retry contract — synthetic reference

A transaction that fails after acquiring the station row lock must be treated
as aborted. The caller must roll back the entire transaction before retrying;
it must never retry only the failed statement or continue using the failed
connection transaction.

The reference retry policy is:

- Retry only PostgreSQL SQLSTATE `40P01` (deadlock detected) and
  `40001` (serialization failure).
- Use at most three total attempts (the initial attempt plus two retries).
- Apply bounded exponential backoff with full jitter: random delay in
  `[0, 25 ms]` before attempt 2 and `[0, 50 ms]` before attempt 3.
- Keep callback execution and retry scheduling under a caller-supplied
  monotonic deadline. A callback that returns after the deadline is rolled
  back rather than committed. Configure a driver/server statement timeout as
  well to bound blocking database calls and commit I/O.
- Do not automatically retry constraint violations, business-rule errors,
  connection/authentication failures, or unknown SQLSTATE values.
- Reuse the same tenant/station-scoped idempotency key and identical command
  payload on every attempt. Never generate a new key during retry.
- Resolve an ambiguous commit by reconnecting and looking up the original
  idempotency key before deciding whether to resubmit. Do not blindly replay
  a command with a new key.

Backoff randomness and sleeping must be injected in tests. Synthetic tests
must prove the attempt ceiling, full rollback between attempts, retryable
SQLSTATE allowlist, stable idempotency key, deadline handling, and no retry
for business-rule failures. This policy is a reference contract, not a
production driver implementation; production adoption still requires
load testing and operational review.

## Retry helper implementation — synthetic reference

The driver-independent helper in `backend/postgres/transaction_retry.py`
implements the bounded policy above. It obtains a fresh connection for every
attempt and executes the complete callback inside that connection's
transaction context; an exception therefore exits and rolls back the whole
transaction before retry logic runs. It closes each connection best-effort.

The helper accepts injected monotonic clock, sleep and full-jitter source so
the deadline, 25ms/50ms caps and retry ceiling are deterministic in tests.
A connection factory that returns after the deadline is closed without
starting the callback. A late successful callback raises inside the transaction
context and rolls back. The helper cannot interrupt a blocked driver call or
guarantee that commit I/O itself finishes before the deadline; production
callers must also configure driver/server statement and connection timeouts. Only SQLSTATE
40P01 and 40001 are retried. The operation callback is responsible for
reusing the same scoped idempotency key and byte-for-byte equivalent
command inputs. The helper does not retry ambiguous commits: callers must
reconnect and query the original idempotency key before any resubmission.

Run the focused contract tests from the repository root:

    PYTHONPATH=backend python -m unittest discover -s backend -p 'test_transaction_retry.py' -v

These tests use fake connections and synthetic SQLSTATE exceptions only.
The helper is not wired into a production write path; production adoption
still requires integration review, load testing and operational approval.


## Ambiguous commit resolution helper — synthetic reference

`backend/postgres/ambiguous_commit.py` provides a deliberately fail-closed
resolution primitive. The caller supplies a lookup that queries the
authoritative database with the original tenant/station-scoped idempotency
key. If a committed result exists, it is returned. If no result is visible,
the helper raises `AmbiguousCommitUnresolved`; it never resubmits the command
or generates a replacement key. Callers must reconcile transaction outcome
and repeat the lookup under an explicit recovery policy before considering
any resubmission. The included tests use synthetic lookup results only.

Run its focused tests from the repository root:

    PYTHONPATH=backend python -m unittest discover -s backend -p 'test_ambiguous_commit.py' -v

This is not yet integrated with the ledger write boundary or a real
idempotency table. That integration requires PostgreSQL-backed verification
of the unique scoped key and stored command result before production use.
