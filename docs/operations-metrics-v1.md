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
audit. Each process must be configured with a fresh random UUID for its
lifetime; do not derive it from a hostname, tenant, actor, station or request.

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

A worker should publish at a bounded cadence comfortably shorter than the
freshness window and retire its row during graceful shutdown. After an abrupt
process death, its last snapshot can remain in the aggregate until it becomes
stale; this creates a bounded overlap window after a rapid restart. The
aggregator fails closed when no worker snapshots are fresh or when the worker
limit is exceeded.

Only PostgreSQL pool gauges and counters are aggregated. Reconciliation
monitor observations remain process-local: their tumbling windows do not
share a durable common boundary and must not be naively summed.

The authenticated WSGI metrics gateway accepts an optional
`aggregate_pool_metrics` callback. When supplied, the local pool argument may
be `None`; the callback must return exactly
`{"pool_snapshot": ..., "worker_count": ...}`. The gateway invokes it only
after verified identity and exact supervisor authorization, validates the
aggregate against the fixed schema, renders the aggregate pool metrics plus a
`fuelops_postgres_pool_workers` gauge, and continues to render the local
reconciliation monitor separately. Missing or stale worker snapshots,
worker-limit violations, malformed aggregate results and database errors
become generic 503 responses. The default process-local composition remains
unchanged when no callback is supplied.

A host callback should acquire one bounded connection lease for each scrape,
call `aggregate_worker_snapshots(connection)`, and release the lease before
returning. The aggregator owns a bounded read transaction so the lease is
returned idle. Do not reuse a connection concurrently or expose worker UUIDs.

Example composition (the host still supplies its own verified identity and
private-network controls):

```python
def read_cluster_pool_metrics():
    with metrics_read_pool.lease() as connection:
        return aggregate_worker_snapshots(connection)

app = application(
    None, reconciliation_monitor, verifier, issuer, audience,
    emit=telemetry_sink,
    reader_tenant="synthetic-ops",
    reader_actor="metrics-reviewer",
    aggregate_pool_metrics=read_cluster_pool_metrics,
)
```

This is an opt-in WSGI composition only: no listener, scheduler, scrape
target, TLS configuration or production identity integration is added.

## Verification

Run from the repository root:

    python -m unittest discover -s backend -p 'test_*.py' -v

The PostgreSQL integration tests use isolated disposable schemas and synthetic
UUIDs/snapshots. They cover aggregation across workers, replacement rather
than double-counting, stale-row expiry, graceful retirement, worker-count
bounds, strict schema validation and omission of worker identities. No
production credentials, live station data, merge or deployment are part of
this reference slice.

Production adoption still requires a reviewed publisher cadence, host
composition, TLS/private scrape topology, reconciliation aggregation design,
alert thresholds/routing, retention, access controls, privacy/security review,
operational runbooks and device/service UAT.
