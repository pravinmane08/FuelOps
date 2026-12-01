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

The new WSGI composition exposes exactly:

| Method | Path | Access |
| --- | --- | --- |
| GET | /v1/operations/metrics | One exact configured global supervisor |

Build it with the process-local pool and reconciliation monitor, the trusted
token verifier, issuer and audience, a telemetry sink, and explicit
reader_tenant / reader_actor configuration. The application composes
VerifiedIdentityMiddleware before dispatch and RequestTelemetry outside it.
The verifier must cryptographically validate the token; this module does not
decode or trust caller-provided identity headers.

Authentication runs before either metrics snapshot is read. A valid token is
still denied unless its verified principal is a supervisor whose tenant and
actor exactly match the out-of-band configured metrics reader. Metrics are
process-wide, so station scope or a supervisor role alone is insufficient.
Caller-supplied principal objects and identity headers are discarded by the
verified identity boundary.

Only GET is accepted. Query parameters are rejected. The response has a
fixed Prometheus content type, no-store caching and nosniff protection, with
a 16 KiB maximum body. Metric names and labels are fixed by the formatter;
no tenant, actor, station, shift, request, DSN, token or exception data is
included. Snapshot and formatting failures return a generic 503 response.

Example composition:

    app = application(
        pool, reconciliation_monitor, verifier, issuer, audience,
        emit=telemetry_sink,
        reader_tenant="synthetic-ops",
        reader_actor="metrics-reviewer",
    )

The route is a reference WSGI app only. It opens no socket, configures no
scrape target, adds no background worker and does not enable a production
identity provider. Any future host must supply TLS, private network binding,
scrape authentication, deployment controls and approved cross-worker
aggregation before use. Process-local values must not be presented as
cluster-wide totals.

## Verification

Run from the repository root:

    python -m unittest discover -s backend -p 'test_*.py' -v

Synthetic tests verify successful exposition, exact-reader authorization,
authentication before snapshot access, method/path/query rejection, bounded
response headers and size, fixed telemetry classification, generic failure
handling and omission of identity/provider details. Tests use only synthetic
claims, in-memory snapshot providers and reserved .synthetic.invalid issuer
names. No network, production credentials, live station data, merge or
deployment is part of this reference slice.

Production adoption still requires reviewed identity configuration, TLS and
private scrape topology, cross-worker aggregation, alert thresholds/routing,
retention, access controls, privacy/security review, operational runbooks and
device/service UAT.
