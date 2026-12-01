# Synthetic operations metrics exposition v1

This workstream adds a bounded, secret-safe formatting boundary for the
process-local PostgreSQL pool and reconciliation monitor snapshots. It is a
pure formatter, not a production exporter or monitoring service.

## Contract

- `SyntheticConnectionPool.metrics_snapshot()` returns current connection
  gauges and monotonic counters under the pool condition lock.
- `ReconciliationMonitor.metrics_snapshot()` returns the fixed adverse
  outcome counters for the current tumbling window under the monitor lock.
- `render_prometheus_metrics(pool_snapshot, reconciliation_snapshot)`
  validates both exact schemas and emits deterministic Prometheus text format.

The exposition includes pool capacity, idle/leased/creating/waiting gauges,
pool lifecycle counters, the configured reconciliation threshold and window,
and saturating per-outcome observations. The only label is `outcome`, whose
value must be one of `conflict`, `non_fresh`, `not_observed` or
`unavailable`.

The renderer fails closed on extra or missing fields, booleans in integer
positions, negative/oversized counters, inconsistent pool gauges, mismatched
acquisition counters, invalid window settings, unknown outcome labels and
counts above the configured threshold. It never accepts caller-defined metric
names or labels.

## Example

```python
from postgres.metrics_exposition import render_prometheus_metrics

body = render_prometheus_metrics(
    pool.metrics_snapshot(),
    reconciliation_monitor.metrics_snapshot(),
)
```

The returned string can be passed to a separately reviewed metrics host. This
change deliberately adds no HTTP route, listener, scrape loop, external sink,
background worker, durable storage or cross-process aggregation. Any future
host must authenticate and authorize access before reading or exposing the
snapshot, use an approved TLS/network boundary, and avoid adding request,
tenant, actor, station, shift, DSN or token labels.

## Verification

```sh
python -m unittest backend.postgres.test_metrics_exposition -v
python -m unittest backend.postgres.test_reconciliation_monitor -v
```

Tests use only synthetic snapshots and in-memory fixtures. They verify fixed
metric names, fixed labels, deterministic output, defensive snapshot copies,
schema validation, cardinality limits and fail-closed behavior.

Production adoption still requires an approved exporter and scrape topology,
cross-worker aggregation, alert thresholds and routing, access controls,
retention, privacy/security review, operational runbooks and UAT. No live
connection, station data, credentials, network call, merge or deployment is
part of this reference slice.
