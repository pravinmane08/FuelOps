# Synthetic operations metrics exposition and gateway v1

This workstream provides a bounded, secret-safe Prometheus endpoint for
process-local PostgreSQL pool and reconciliation monitor snapshots. It is an
opt-in WSGI composition, not a production monitoring service or network host.

## Metrics contract

- SyntheticConnectionPool.metrics_snapshot() returns fixed pool gauges and
  monotonic counters under the pool condition lock.
- ReconciliationMonitor.metrics_snapshot() returns fixed adverse-outcome
  counters for its current process-local tumbling window under the monitor
  lock.
- render_prometheus_metrics(pool_snapshot, reconciliation_snapshot) validates
  both exact schemas and emits deterministic Prometheus text format.

The exposition includes pool capacity, idle/leased/creating/waiting gauges,
pool lifecycle counters, the reconciliation threshold and window, and
saturating per-outcome observations. The only label is outcome, whose value
must be conflict, non_fresh, not_observed or unavailable.

The renderer rejects extra or missing fields, booleans in integer positions,
negative or oversized counters, inconsistent pool gauges, mismatched
acquisition counters, invalid window settings, unknown outcome labels and
counts above the configured threshold. It accepts no caller-defined metric
names or labels.

## Authenticated endpoint

The WSGI composition exposes exactly:

| Method | Path | Access |
| --- | --- | --- |
| GET | /v1/operations/metrics | One exact configured global supervisor |

Build it with the process-local pool and reconciliation monitor, the trusted
token verifier, issuer and audience, a telemetry sink, and explicit
reader_tenant / reader_actor configuration. Authentication runs before
either metrics snapshot is read. Only the exact configured global supervisor
can read the process-wide metrics surface.

Only GET is accepted. Query parameters are rejected. The response has a fixed
Prometheus content type, no-store caching and nosniff protection, with a
16 KiB maximum body. Metric names and labels are fixed; no tenant, actor,
station, shift, request, DSN, token or exception data is included.

## Cross-worker PostgreSQL pool aggregation

Migration 0014 adds one latest-value JSONB snapshot row per worker process.
The table is operational telemetry, not an append-only business or security
audit. Each process must use a fresh random UUID for its lifetime; do not
derive it from a hostname, tenant, actor, station or request.

- publish_worker_snapshot(connection, worker_uuid, pool.metrics_snapshot())
  validates the exact process-local schema, prunes expired rows using the
  PostgreSQL clock, and atomically replaces that worker's latest snapshot.
- aggregate_worker_snapshots(connection) reads only rows fresh within the
  default 90-second window, rejects more than 128 active workers, validates
  every JSONB payload again, and sums pool gauges and monotonic counters.
- retire_worker_snapshot(connection, worker_uuid) removes the row on graceful
  shutdown. Abruptly terminated workers age out after the freshness window.
- render_prometheus_pool_metrics(aggregate, worker_count=..., max_pool_size=4096)
  emits fixed pool metric names plus the live worker count. Worker UUIDs are
  never exposed as metric labels or values.

Only PostgreSQL pool gauges and counters are aggregated. Reconciliation
monitor observations remain process-local: their tumbling windows do not
share a durable common boundary and must not be naively summed.

The authenticated WSGI metrics gateway accepts an optional
aggregate_pool_metrics callback. When supplied, the local pool argument may
be None; the callback must return exactly
{"pool_snapshot": ..., "worker_count": ...}. The gateway invokes it only
after verified identity and exact supervisor authorization, validates the
aggregate against the fixed schema, renders the aggregate pool metrics plus a
fuelops_postgres_pool_workers gauge, and continues to render the local
reconciliation monitor separately. Missing or stale worker snapshots,
worker-limit violations, malformed aggregate results and database errors
become generic 503 responses. The default process-local composition remains
unchanged when no callback is supplied.

A host callback should acquire one bounded connection lease for each scrape,
call aggregate_worker_snapshots(connection), and release the lease before
returning. The aggregator owns a bounded read transaction so the lease is
returned idle. Do not reuse a connection concurrently or expose worker UUIDs.

## Opt-in worker publisher lifecycle

The documented publisher cadence and graceful-retirement gap now has a
reusable implementation in backend/postgres/metrics_publisher.py:
WorkerMetricsPublisher.

- Construction is inert. A host explicitly calls start() after migration 0014
  is applied; no WSGI request or import starts a thread.
- A fresh random UUID is generated per publisher by default. An explicit
  canonical UUID is accepted for deterministic tests only.
- The first pool snapshot is published immediately, then every 20 seconds by
  default. The interval is bounded to 0.1–300 seconds and must be no more than
  one third of the configured freshness window. The freshness window remains
  bounded to 5–3600 seconds and defaults to 90 seconds.
- Every cycle takes a secret-safe snapshot from the observed pool, validates
  the fixed pool schema, acquires one lease from a separate metrics-write pool,
  and calls publish_worker_snapshot with the same freshness window. A separate
  write pool prevents the publisher's own lease from inflating the pool being
  measured.
- Transient snapshot or database errors are not logged or exposed. They
  increment a generic failure counter and the next bounded tick retries.
  status_snapshot() returns only lifecycle state, counts, retirement status
  and the age of the last successful publish; it includes no worker UUID or
  exception text.
- close(timeout_seconds=5) signals the loop, waits for an in-flight publish,
  then attempts exactly one graceful retirement using the write pool. It
  returns False if the thread did not stop before the timeout or retirement
  failed. A timed-out close never races retirement against an in-flight
  publish.
- Shutdown order is publisher.close(), then the observed pool and metrics-write
  pool. If close returns False while state is still running, keep the write
  pool alive until the publisher stops. If the process is terminated
  abruptly, PostgreSQL freshness expiry is the fallback cleanup mechanism.
- The thread is daemonized so it cannot keep a terminating process alive, but
  the host must still call close() during normal graceful shutdown.

Example opt-in construction:

    publisher = WorkerMetricsPublisher(
        observed_pool=application_pool,
        metrics_write_pool=metrics_write_pool,
        interval_seconds=20,
        stale_after_seconds=90,
    )
    publisher.start()

The host remains responsible for a trusted, bounded connection factory and
for keeping the separate metrics-write pool available until retirement ends.
The publisher is not automatically attached to the WSGI gateway or any server
process manager; each host must explicitly own its startup and shutdown calls.

## Verification

Run from the repository root:

    python -m unittest discover -s backend -p 'test_*.py' -v

The PostgreSQL integration tests use isolated disposable schemas and synthetic
UUIDs/snapshots. They cover aggregation across workers, replacement rather
than double-counting, stale-row expiry, graceful retirement, worker-count
bounds, strict schema validation, omission of worker identities, and the
publisher's immediate/periodic write and graceful-retirement lifecycle. The
publisher unit tests cover bounded cadence, one-shot startup, failure
accounting, shutdown timeouts and the no-race retirement guarantee.

No production credentials, live station data, merge or deployment are part
of this reference slice.

Production adoption still requires reviewed host composition, TLS/private
scrape topology, reconciliation aggregation design, alert thresholds/routing,
retention, access controls, privacy/security review, operational runbooks and
device/service UAT.


## Opt-in service-host lifecycle composition

The missing host ownership boundary now has a reusable synthetic composition
in \`backend/postgres/operations_metrics_host.py\`:
\`OperationsMetricsHost\`.

The host receives two already-constructed bounded pools:

- \`observed_pool\` is the application pool whose gauges and counters are
  published. It is never used for metrics writes or scrapes.
- \`metrics_pool\` is a separate bounded pool used for publisher writes,
  migration preflight, and authenticated aggregate reads.

Construction is inert. It creates the publisher and authenticated WSGI
application but does not start a thread, open a database connection, or bind a
network listener. The caller explicitly invokes \`start()\` after the database
is provisioned. Startup obtains one metrics-pool lease, runs the read-only
checksum/schema migration preflight inside a transaction, and starts the
publisher only when every repository migration is current. Pending migrations,
checksum drift, schema mismatch and database errors fail closed with a
generic startup error.

The WSGI callable exposes the existing authenticated metrics gateway. Its
aggregate callback runs only after token verification and exact configured
global-supervisor authorization. The callback takes one bounded lease from
\`metrics_pool\`, aggregates fresh worker snapshots using the same configured
freshness window as the publisher, and returns the connection transaction-idle
to the pool.

The host owns both supplied pools and enforces this shutdown order:

1. Stop the publisher and wait for its in-flight publish and retirement.
2. Reject new aggregate reads and wait for existing scrape reads to drain.
3. Close the observed application pool.
4. Close the separate metrics pool.

If the publisher is still running or a scrape has not drained before the
bounded timeout, \`close()\` returns false and leaves both pools open. Call
\`close()\` again after the in-flight work settles. If retirement failed but
the publisher stopped, the host can safely close both pools; PostgreSQL's
freshness expiry is the bounded cleanup fallback, and \`close()\` still returns
false to report the failed retirement. \`status_snapshot()\` exposes lifecycle
counts only and no worker UUID, database detail or exception text.

Example composition (the pools, verifier and telemetry sink remain trusted
injected dependencies):

    host = OperationsMetricsHost(
        observed_pool=application_pool,
        metrics_pool=metrics_pool,
        reconciliation_monitor=monitor,
        verifier=verified_token_verifier,
        issuer=trusted_issuer,
        audience=trusted_audience,
        emit=telemetry_sink,
        expected_schema="fuelops",
        reader_tenant="synthetic-ops",
        reader_actor="metrics-reviewer",
    )
    host.start()
    try:
        serve_with_separately_reviewed_wsgi_server(host)
    finally:
        if not host.close(timeout_seconds=5):
            # Keep both pools alive while status_snapshot() reports an
            # active publisher or scrape; retry close after it has settled.
            pass

This module is a WSGI lifecycle composition, not a web server. It does not
bind a socket, configure TLS, select a public scrape target, create a real
identity provider, or change production service startup. A separately reviewed
server must enforce private-network/TLS policy before exposing the callable.
All tests use fake pools, synthetic identities and synthetic migration plans;
PostgreSQL aggregation/publisher behavior remains covered by the disposable
PostgreSQL integration suite.
