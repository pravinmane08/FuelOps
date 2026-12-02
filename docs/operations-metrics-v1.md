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
in `backend/postgres/operations_metrics_host.py`:
`OperationsMetricsHost`.

The host receives two already-constructed bounded pools:

- `observed_pool` is the application pool whose gauges and counters are
  published. It is never used for metrics writes or scrapes.
- `metrics_pool` is a separate bounded pool used for publisher writes,
  migration preflight, and authenticated aggregate reads.

Construction is inert. It creates the publisher and authenticated WSGI
application but does not start a thread, open a database connection, or bind a
network listener. The caller explicitly invokes `start()` after the database
is provisioned. Startup obtains one metrics-pool lease, runs the read-only
checksum/schema migration preflight inside a transaction, and starts the
publisher only when every repository migration is current. Pending migrations,
checksum drift, schema mismatch and database errors fail closed with a
generic startup error.

The WSGI callable exposes the existing authenticated metrics gateway. Its
aggregate callback runs only after token verification and exact configured
global-supervisor authorization. The callback takes one bounded lease from
`metrics_pool`, aggregates fresh worker snapshots using the same configured
freshness window as the publisher, and returns the connection transaction-idle
to the pool.

The host owns both supplied pools and enforces this shutdown order:

1. Stop the publisher and wait for its in-flight publish and retirement.
2. Reject new aggregate reads and wait for existing scrape reads to drain.
3. Close the observed application pool.
4. Close the separate metrics pool.

If the publisher is still running or a scrape has not drained before the
bounded timeout, `close()` returns false and leaves both pools open. Call
`close()` again after the in-flight work settles. If retirement failed but
the publisher stopped, the host can safely close both pools; PostgreSQL's
freshness expiry is the bounded cleanup fallback, and `close()` still returns
false to report the failed retirement. `status_snapshot()` exposes lifecycle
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

OperationsMetricsHost remains a WSGI lifecycle composition; it does not bind a
socket or configure TLS itself. The separately managed PrivateMetricsTLSServer
described below can provide a private mutual-TLS transport without changing
production service startup. It does not create an identity provider or select a
public scrape target. All tests use fake pools, synthetic identities and
synthetic migration plans; PostgreSQL aggregation/publisher behavior remains
covered by the disposable PostgreSQL integration suite.


## Private IPv4 mutual-TLS WSGI transport (opt-in)

backend/postgres/private_metrics_server.py provides PrivateMetricsTLSServer
for the authenticated metrics WSGI callable. It is an optional transport
adapter; it does not alter application startup or start when imported or
constructed.

- start() is the only operation that creates a listening socket. The bind
  host must be an IPv4 loopback address or an RFC1918 address (10/8,
  172.16/12, or 192.168/16). Hostnames, public, unspecified, multicast,
  link-local, documentation and IPv6 addresses are rejected before binding.
- TLS 1.2 is the minimum; compression and renegotiation are disabled where
  supported. The server requires a client certificate issued by the configured
  client CA. Use a dedicated metrics-client CA, not a general-purpose CA.
- The existing WSGI bearer-token verification and exact global-supervisor
  authorization remain mandatory after the TLS handshake. mTLS is an
  additional transport control, not a replacement for application identity.
- The default bind is 127.0.0.1:9443. Port 0 is accepted only on loopback
  for ephemeral tests; production configuration must use a reviewed, fixed
  private port. Socket/handshake timeout is bounded to 0.1-10 seconds.
- One request is handled at a time with an eight-connection listen backlog.
  The HTTP Server header is fixed, request paths are not access-logged, and
  standard WSGI exception output is suppressed to avoid leaking request or
  provider details. Use the authenticated endpoint's own safe telemetry for
  operational visibility.
- close(timeout_seconds=...) stops accepting new requests and waits for an
  in-flight request. If it returns false, keep the metrics host and both pools
  alive, then retry shutdown. Close the TLS server before calling
  OperationsMetricsHost.close() so no new scrape can race pool shutdown.

Example (all file paths and identities below are deployment-owned inputs, not
repository defaults):

    host = OperationsMetricsHost(...)
    host.start()
    server = PrivateMetricsTLSServer(
        host,
        certificate_file="/run/secrets/metrics-server.crt",
        private_key_file="/run/secrets/metrics-server.key",
        client_ca_file="/run/secrets/metrics-client-ca.crt",
        host="127.0.0.1",
        port=9443,
    )
    server.start()
    try:
        wait_for_process_shutdown()
    finally:
        if server.close(timeout_seconds=5):
            host.close(timeout_seconds=5)
        # If close returns false, retain the host/pools and retry after the
        # current request finishes; do not force-close an active scrape.

The CI tests generate a short-lived synthetic CA, server certificate and
client certificate, bind only to loopback, prove a trusted client succeeds and
an uncredentialed client is rejected, and exercise bounded shutdown. No real
certificate, key, endpoint, network target or monitoring provider is stored
in the repository. This adapter is not a reverse proxy, load balancer, public
listener, firewall rule or production service deployment. Production use
still requires dedicated certificate issuance, an approved rotation controller,
firewall policy, monitoring-client identity management, security review and
service UAT.

## Certificate bundle rotation (opt-in)

PrivateMetricsTLSServer.reload_certificates() reloads the currently configured
certificate, private key and client CA files. A replacement bundle can instead
be supplied by passing all three paths together:

    server.reload_certificates(
        certificate_file="/run/secrets/metrics-v2/server.crt",
        private_key_file="/run/secrets/metrics-v2/server.key",
        client_ca_file="/run/secrets/metrics-v2/client-ca.crt",
    )

The method builds a complete candidate SSLContext before changing the active
listener. Certificate-chain/key loading and client-CA loading must all succeed;
then one lock-protected context swap applies the bundle to future TLS
handshakes. Existing TLS connections are not interrupted. A failed candidate
raises only metrics_tls_certificate_reload_failed, leaves the last-known-good
context and configured paths unchanged, and does not disclose OpenSSL details
or file paths. Supply all three replacement paths together or none; partial
bundles are rejected.

Use immutable, permission-restricted, versioned certificate files and invoke
rotation from an explicitly managed operator/controller after the complete
bundle is available. The server does not watch files, schedule rotation, issue
certificates, publish trust bundles or automatically retry failures. A reload
only proves that the configured files can be loaded and the private key matches
the certificate chain; it does not check certificate expiry, SAN policy,
revocation/CRL/OCSP, key-strength policy or monitoring-client inventory. Those
checks and alerting belong to the separately reviewed certificate-management
process. Only future handshakes use the replacement context; established
connections retain their existing TLS session until they close.

This implementation uses Python's standard-library wsgiref server as a
small, synchronous reference adapter for loopback/private-network contract
tests. It is not a hardened production HTTP server and must not be exposed
directly to untrusted networks. Production adoption should use a separately
reviewed server or proxy that preserves the same private bind, TLS and
mandatory client-certificate policy, plus firewall restrictions.

## Explicit TLS certificate health inspection (opt-in)

`backend/postgres/certificate_health.py` provides the read-only
`inspect_server_certificate()` function for a separately managed certificate
controller. It checks the configured server certificate without reading the
private key or changing the running TLS context.

The inspector reports only a fixed status, UTC validity dates and seconds until
expiry. Status values are:

- `healthy`: currently valid, exact configured IPv4 address appears in the
  Subject Alternative Name extension, serverAuth Extended Key Usage is present,
  and remaining validity exceeds the configured warning window.
- `expiring_soon`: the certificate is otherwise valid but its remaining
  lifetime is at or below the configured warning window (seven days by default).
- `expired`, `not_yet_valid`, `san_mismatch`, or
  `server_auth_missing`: the certificate must not be treated as healthy.

Common Name fallback is not accepted. The configured expected host must be an
IPv4 literal, matching the private metrics server's bind policy. The warning
window is bounded to 90 days. Inspection uses the OpenSSL command-line utility
with an argument array (no shell), a bounded timeout, and generic sanitized
errors; certificate paths, subjects, key material and OpenSSL diagnostics are
never included in the returned snapshot.

A separately reviewed controller may call the inspector on a bounded cadence,
emit a low-cardinality status metric, and route warnings through the approved
operations/security alert path. This module deliberately starts no thread,
scheduler, watcher, listener or notification integration. It does not reload
certificates automatically; the controller must explicitly coordinate an
approved complete-bundle rotation and verify the new bundle after reload.

This first inspection boundary checks the server leaf certificate's validity,
IP SAN and serverAuth EKU only. It does not validate CRL/OCSP revocation,
intermediate-chain policy, client-CA bundle expiry, key-strength policy,
certificate issuance or monitoring-client inventory. Those checks remain
separate certificate-management and security-review responsibilities. The
private metrics server itself does not invoke this inspector automatically, so
deployments must not assume that rotation/startup is gated by this status.

The synthetic tests generate temporary RSA certificates for healthy, expiring,
SAN-mismatch and client-only-EKU cases, and use an injected clock to exercise
expired and not-yet-valid states. No real certificate, key, path, provider,
production endpoint or monitoring target is committed.


## Dedicated client-CA bundle health inspection (opt-in)

The mTLS server trust bundle has a separate read-only inspector in
backend/postgres/certificate_health.py: inspect_client_ca_bundle().

- Accepts one to eight PEM certificates and at most 1 MiB of file content.
  Non-certificate material, duplicate DER certificates, malformed PEM and
  oversized bundles fail closed before any status is returned.
- Inspects every certificate independently with OpenSSL using a bounded
  command timeout. It reads public certificate material only; no private key
  is opened or returned.
- Requires every member to assert Basic Constraints CA:TRUE and Key Usage
  Certificate Sign. A server/client leaf certificate or a CA that cannot sign
  certificates is not considered a healthy client trust anchor.
- The aggregate status is unhealthy if any member is expired, not yet valid,
  lacks the CA constraint or lacks keyCertSign. Otherwise the earliest
  notAfter controls the expiring-soon warning window (seven days by default,
  bounded to 90 days).
- The returned snapshot contains only status, certificate count, earliest
  expiry in UTC and seconds until that expiry. It does not disclose subjects,
  issuers, serials, fingerprints, file paths, PEM contents or OpenSSL output.

This is an explicit inspection function, not a watcher or controller. It does
not validate certificate-chain relationships, CRL/OCSP revocation, client
inventory, key strength, certificate issuance, trust-bundle distribution or
rotation. The caller must schedule inspection and route a low-cardinality
status through the separately reviewed security/operations alert path. The
synthetic tests use temporary CA/non-CA certificates and never contact a
network endpoint or real identity provider.


## Offline client-certificate CRL revocation inspection (opt-in)

The module backend/postgres/certificate_health.py provides
inspect_client_certificate_revocation() for a separately managed mTLS
certificate controller. It performs a network-independent check against one
supplied PEM certificate, one supplied PEM CRL and the configured client-CA
PEM trust bundle.

- Reads at most 64 KiB for the client certificate and 1 MiB each for the CRL
  and trust bundle. The trust bundle retains the existing one-to-eight
  certificate limit. Extra material, malformed PEM and oversized files fail
  with one generic inspection error.
- Requires the client certificate's direct issuer to appear exactly once in
  the trust bundle. The issuer must be current, assert CA:TRUE, and permit
  both keyCertSign and cRLSign.
- Verifies the client certificate signature and CRL signature with that same
  issuer. The CRL issuer name must match; the client certificate must be
  current and explicitly carry the clientAuth EKU.
- Requires a CRL nextUpdate, rejects future thisUpdate, expired CRLs,
  delta CRLs, indirect CRLs and restricted CRL scopes that this implementation
  does not interpret.
- Checks the client certificate serial against the verified CRL. A listed
  serial returns revoked; a current, correctly signed CRL that does not list
  it can return good. A configurable five-minute default freshness warning
  returns crl_expiring_soon before the CRL becomes stale.
- The snapshot contains only a fixed status, CRL update timestamps and seconds
  until CRL expiry. It never returns the client subject, issuer, serial,
  fingerprint, PEM bytes, file paths, private keys or parser diagnostics.

Other fixed statuses distinguish expired/not-yet-valid client certificates,
missing clientAuth, unresolved or ambiguous issuers, CA/key-usage policy
failures, signature failures, CRL issuer mismatch, stale/future CRLs and
unsupported CRL forms. Malformed or unverifiable input fails closed.

This is deliberately a direct-issuer CRL check, not full PKIX path building.
The direct issuer must be present in the supplied trust bundle; intermediate
chain construction, cross-signing, CRL distribution-point retrieval, delta
CRL merging, indirect CRLs and OCSP are not implemented. No DNS, HTTP, LDAP or
other network access is performed. A caller must obtain and distribute a
fresh CRL out of band, schedule this explicit inspector, and route only its
low-cardinality status through a separately reviewed alert path. The function
does not start a scheduler, fetch revocation data, update trust, or gate the
TLS listener automatically.

The synthetic tests create temporary RSA CA/client identities and signed
CRLs with the pinned cryptography dependency. They cover good/revoked
certificates, CRL freshness and signature, certificate signature, issuer
selection, clientAuth and CA key usage, unsupported delta/indirect CRLs,
certificate validity and bounded malformed inputs. No production
certificates, credentials, station data, network endpoint, merge or deployment
are used.

## Offline mTLS client certificate path validation (opt-in)

`backend/postgres/certificate_health.py` now provides
`inspect_client_certificate_chain()` for a separately managed mTLS
certificate controller. It builds a client-authentication path from one leaf
certificate, a separately supplied intermediate bundle and a trust-anchor
bundle. Trust anchors are never mixed with untrusted intermediate candidates.

- Each PEM bundle is bounded to 1 MiB and at most eight certificates; the leaf
  is bounded to 64 KiB. Malformed material, duplicate certificates across the
  intermediate and trust bundles, and a leaf duplicated in either bundle fail
  with one generic inspection error.
- The pinned `cryptography==44.0.1` X.509 client verifier performs offline path
  construction and validation. It checks certificate signatures and validity,
  client-authentication purpose, critical extensions, CA constraints,
  path-length constraints and name constraints. The configured maximum
  intermediate depth is bounded to 1–8.
- The leaf must be a non-CA certificate with the clientAuth EKU. Every supplied
  intermediate and trust anchor must have a critical Basic Constraints
  CA:TRUE extension and keyCertSign permission.
- Every public key in the verified path must meet the fixed strength policy:
  RSA 2048–8192 bits with exponent at least 65537, NIST P-256/P-384/P-521,
  Ed25519 or Ed448. DSA, unknown key types and other EC curves are rejected.
  The minimum RSA size is configurable only from 2048 to 4096 bits.
- The fixed result status is `valid`, `key_too_weak`, a bounded policy status
  such as `client_auth_missing` / `intermediate_not_ca`, or `chain_invalid`.
  The snapshot contains only path length and the earliest expiry timestamp;
  it does not expose subjects, issuers, serials, fingerprints, PEM, paths,
  public-key bytes or private keys.

No AIA, DNS, HTTP, LDAP, CRL distribution point or other network retrieval is
performed. This path validator does not perform revocation checking and does
not change the existing `inspect_client_certificate_revocation()` behavior:
that separate CRL inspector remains a direct-issuer check. OCSP, CRL retrieval
and refresh, intermediate-chain revocation policy, automated scheduling,
alert delivery, certificate issuance and rotation remain separate work.

The synthetic tests build temporary RSA root/intermediate/client chains and
exercise direct and intermediate paths, untrusted/missing issuers, path-length
and name constraints, clientAuth, CA/key-usage policy, expiry, weak RSA keys,
duplicate bundles and configuration bounds. No production certificate,
identity, private key, network endpoint or live station data is used.


## Offline full-chain client-certificate CRL validation (opt-in)

backend/postgres/certificate_health.py now provides
inspect_client_certificate_chain_revocation(). It combines the existing
offline PKIX client-authentication path builder and key-strength policy with
CRL checks for every certificate below the configured trust anchor.

- Accepts one client leaf, one-to-eight trust anchors, an optional one-to-eight
  intermediate bundle, and a PEM bundle containing one-to-nine full CRLs (one per possible issuer
  for the configured maximum of eight intermediate certificates).
  Each input remains bounded to 64 KiB for the leaf and 1 MiB for each bundle.
  Malformed PEM, duplicate DER CRLs, extra non-PEM material and oversized
  inputs fail with one generic inspection error.
- The same PKIX verifier validates clientAuth purpose, signatures, validity,
  CA constraints, path length, name constraints and critical extensions.
  The existing RSA/EC/EdDSA public-key policy is applied before revocation.
- The CRL bundle must contain exactly one CRL for each issuing CA in the
  verified path: the leaf issuer and every intermediate issuer up to the
  trust anchor. A missing, ambiguous or unrelated CRL fails closed.
- Each CRL is matched to the exact issuer certificate by issuer name and
  AuthorityKeyIdentifier when present. The issuer must be a valid CA with
  keyCertSign and cRLSign. Both certificate-path and CRL signatures are
  verified using the configured issuer public keys.
- Requires a current thisUpdate/nextUpdate interval. Delta, indirect,
  reason-limited, distribution-point-scoped CRLs, unknown critical revoked-entry
  extensions and per-entry certificateIssuer extensions are rejected rather
  than partially applied.
  A listed leaf or intermediate serial returns revoked. A current complete
  set of CRLs that lists neither returns good; an expiring CRL returns
  crl_expiring_soon.
- The result contains only a fixed status, chain length, earliest certificate
  expiry, count of verified CRLs and earliest verified CRL nextUpdate. It
  never returns certificate identities, serials, fingerprints, PEM, paths,
  private keys, provider details or parser diagnostics.

This is an offline, explicit inspection function. It does not retrieve CRLs
from distribution points, implement OCSP, merge delta CRLs, interpret
indirect/reason-scoped CRLs, schedule refresh, gate the TLS listener or update
trust automatically. A separately reviewed controller must obtain and
distribute complete CRLs out of band, call the inspector on a bounded cadence
and route only low-cardinality statuses through an approved alert path.

The synthetic tests generate temporary RSA root/intermediate/client
certificates and issuer-signed CRLs. They cover leaf and intermediate
revocation, missing/ambiguous/unmatched CRLs, issuer key usage and key
identifier checks, signature and freshness failures, unsupported CRL scopes,
duplicate and oversized bundles, and a direct-root path. No production
certificates, credentials, live station data, network endpoint, merge or
deployment are used.


## Offline OCSP response verification (opt-in)

`backend/postgres/ocsp_health.py` provides
`inspect_client_certificate_ocsp_response()` for a separately
managed mTLS certificate controller. It validates one caller-supplied DER OCSP
response for the client leaf after building the leaf's complete offline
client-authentication path with the existing PKIX verifier.

- Binds the OCSP CertID to the exact leaf and its immediate issuer using the
  serial number, issuer-name hash and issuer-key hash. SHA-1 is accepted only
  for the CertID hash; response signatures require SHA-256/384/512 with RSA
  PKCS#1 v1.5 or ECDSA, or Ed25519/Ed448. RSA-PSS response signatures are
  deliberately rejected because the pinned OCSP API does not expose their
  parameters.
- Verifies the BasicOCSPResponse signature using either the immediate issuer
  or one directly issued delegated responder certificate. A delegated
  responder must be currently valid, non-CA, carry id-kp-OCSPSigning and
  digitalSignature usage, satisfy the existing public-key strength policy,
  match the responder ID and issuer key identifier, and have a valid issuer
  signature.
- Requires successful response status and a single matching response. It
  rejects unknown critical response/single-response extensions, malformed
  CertIDs, unsupported signature algorithms, missing nextUpdate, stale or
  future producedAt/thisUpdate values, expired responses, validity windows
  longer than the configured maximum age, and mismatched or unverifiable
  OCSP nonces.
- Defaults to a 24-hour maximum response age/validity window, a five-minute
  clock-skew allowance and a five-minute remaining-validity warning. Each
  bound is explicit and validated. The caller may pass expected_nonce from
  the request context; a response containing a nonce without that context
  fails closed.
- Returns only a fixed status, chain length, UTC response timestamps and
  seconds until nextUpdate. No certificate subject, serial, issuer,
  fingerprint, response bytes, path, private key or parser diagnostics are
  returned.

This is an offline response verifier only. It does not contact an OCSP
responder, discover responder URLs, fetch or refresh responses, start a
scheduler, or gate the TLS listener. It validates the leaf response only;
intermediate-certificate revocation remains covered by the existing
full-chain CRL inspector. Revocation of a delegated OCSP responder certificate
is not checked here and requires the separately reviewed certificate-status
policy. A caller must obtain the response out of band, provide the exact
request nonce context when one was used, and schedule/route health results
through an approved controller. Synthetic tests generate temporary RSA
root/intermediate/client/delegated-responder identities and signed responses;
no network endpoint, production certificate, credential or live station data
is used.


## Bounded certificate-health transition monitor (opt-in)

The module backend/postgres/certificate_monitor.py provides
CertificateHealthMonitor as a process-local policy boundary around the
existing server-certificate, client-CA, CRL, chain and OCSP inspection
functions.

- The caller supplies an inspector, an opaque non-PII monitor handle, an
  explicit interval and a delivery callback. Intervals are bounded from
  30 seconds to 24 hours.
- The caller invokes run_once() from its own scheduler. The monitor never
  starts a background thread, sleeps, opens a socket, discovers a responder,
  fetches a CRL/OCSP response or changes a TLS listener.
- healthy, valid and good normalize to healthy; the known expiring_soon,
  crl_expiring_soon and ocsp_expiring_soon states normalize to warning.
  Revoked, stale, invalid, unknown and all other statuses normalize to
  unhealthy; raw inspector statuses and exceptions are never forwarded.
- Only state transitions are emitted. A first healthy inspection is silent;
  adverse states emit one alert transition, repeated identical states are
  deduplicated, and a return to healthy emits one recovery transition.
- The sink must explicitly return accepted or duplicate. An exception or
  unconfirmed result does not advance the remembered state; the next due
  attempt reuses the same process-local idempotency key.
- Snapshots expose only normalized state, bounded counters and time until
  the next due inspection. The opaque monitor handle is not returned by the
  status API.

This is intentionally process-local deduplication, not a durable scheduler or
exactly-once alert service. The sequence and remembered state reset on process
restart. A production controller must persist transition state and enforce
cross-restart idempotency in its durable outbox/consumer, own scheduler
lifecycle, apply approved alert routing and define certificate inventory and
retention policy. The synthetic tests use a fake monotonic clock, synthetic
status snapshots and an in-memory confirmation callback only; no certificate,
network endpoint, provider or production identity is accessed.


## Durable certificate-health transition outbox (opt-in)

The process-local CertificateHealthMonitor remains available for lightweight
single-process use. For cross-restart state and deduplication, the opt-in
SyntheticCertificateHealthTransitionOutbox in
backend/postgres/certificate_transition_outbox.py adds migration 0015 and
DurableCertificateHealthMonitor.

- The durable monitor submits every normalized observation, including an
  initially healthy observation, to PostgreSQL. This lets a new process detect
  recovery from a previously warning/unhealthy state instead of treating the
  first post-restart healthy result as a silent baseline.
- One row per opaque non-PII monitor handle stores only normalized state,
  a monotonic transition sequence and a database timestamp. No certificate
  subject, issuer, serial, fingerprint, PEM, private key, endpoint, hostname,
  tenant, station or actor is stored.
- A state change and its append-only outbox event commit in one transaction.
  PostgreSQL row locking serializes concurrent observations across workers.
  A persisted per-monitor sequence forms the stable SHA-256 idempotency key,
  so process restarts cannot reset it.
- Initial healthy state is a silent baseline. Initial warning/unhealthy state
  queues an alert. Later warning/unhealthy changes queue alert transitions;
  returning to healthy queues one recovery transition. Unchanged observations
  do not create events.
- The pending reader is bounded to 1–100 events and intentionally at-least-once.
  Consumers must deduplicate using the supplied key and acknowledge only after
  their own sink confirms receipt. Receipts and outbox events are append-only.
- Deferred database constraints require each persisted nonzero state sequence
  to have a matching outbox row. State updates must advance exactly one
  sequence and cannot delete a monitor record.
- DurableCertificateHealthMonitor is caller-scheduled and requires a bounded
  request deadline for each inspection/persistence attempt. It starts no
  thread, opens no listener, contacts no provider and does not configure a
  production scheduler or delivery destination.

The synthetic PostgreSQL tests use disposable schemas, opaque synthetic monitor
handles and fake certificate-status snapshots. They cover restart recovery,
stable sequences, duplicate observations, concurrent workers, pending reads,
idempotent receipts, unknown receipts and append-only guards. No production
certificate, credential, endpoint, station data, merge or deployment is used.

This is a durable state/outbox boundary, not an external alerting guarantee.
Consumers remain responsible for provider-side idempotency and retry; scheduler
ownership, approved routing, retention, certificate inventory, provider
integration, security review and operational UAT remain separate workstreams.


## Durable certificate-health delivery leases and dead-letter recovery (opt-in)

Migration 0016 adds a bounded delivery state machine for the certificate
transition outbox. The new
`backend/postgres/certificate_transition_delivery.py` module provides
`SyntheticCertificateHealthRetryQueue` and
`SyntheticCertificateHealthTransitionConsumer`.

- Claims use PostgreSQL row locks with `SKIP LOCKED`, a random lease token,
  generation number and a 5–600 second lease. The worker must present the
  exact token and generation when acknowledging; receipt insertion and
  completion of the lease occur in one transaction.
- Batch sizes are bounded to 1–100. Attempts are bounded to 1–5 (five by
  default). Classified transient failures use capped exponential backoff;
  unknown, malformed and unconfirmed outcomes fail closed to an immutable
  dead-letter event. An expired final lease is also dead-lettered.
- The stable transition idempotency key is unchanged across attempts and
  requeues. Delivery remains at-least-once: a sink must deduplicate that key.
  A successful external side effect followed by a lost acknowledgement may
  therefore be retried, but cannot create a new logical transition.
- Dead-letter recovery requires an injected authorization callback to return
  the verified reviewer tenant/actor pair and one fixed reason code.
  Requeue increments the delivery generation, resets only retry state and
  appends an immutable audit event. Dead-letter and requeue history are not
  deleted or rewritten.
- Retry state stores only opaque monitor/sequence references, bounded attempt
  metadata, fixed failure codes and lease timestamps. It stores no certificate
  identities, PEM, private keys, provider bodies, response text or credentials.
- The consumer is a one-shot worker contract. It starts no thread or scheduler,
  configures no provider, and opens no network connection. The host owns worker
  cadence, provider selection, provider-side idempotency, alert routing,
  retention and operational review.

Synthetic PostgreSQL tests use disposable schemas, fake sinks and opaque
monitor handles. They cover concurrent claims, lease-bound acknowledgement,
transient backoff, exhaustion, worker-lease expiry, dead-letter requeue
authorization, append-only audit facts and confirmation-before-receipt.
No production certificate, credential, provider endpoint, live station data,
merge or deployment is used.


### Lease enforcement clarification

After migration 0016, the legacy no-lease acknowledgement path remains available
only for unleased, non-dead-lettered events. It atomically marks retry state
complete with the append-only receipt. An active worker lease or dead-lettered
event cannot be bypassed by a legacy consumer; leased consumers must present
the current token and generation.


## Caller-owned certificate-health cycle coordinator (opt-in)

The module backend/postgres/certificate_health_cycle.py adds
CertificateHealthCycle as a one-shot composition boundary for the durable
certificate monitors and leased transition consumer.

- The host scheduler calls run_once(deadline=..., delivery_limit=...) on its
  own cadence. The cycle creates no thread or timer, sleeps nowhere, opens no
  network connection and does not start a service.
- It accepts at most 128 caller-owned DurableCertificateHealthMonitor
  instances and invokes each once in the supplied order with the same
  monotonic request deadline. It then invokes the caller-owned
  SyntheticCertificateHealthTransitionConsumer once with a bounded batch
  from 1 to 100.
- A monitor's fixed result shape is validated before its counters are used.
  Not-due and already-running monitors are counted as skipped. An inspector
  failure that was safely persisted as unhealthy is reported as a partial
  cycle; a persistence failure is also reported as partial while the cycle
  still attempts to deliver already-persisted transitions from other monitors.
- A thrown dependency error, malformed result or exhausted shared deadline
  stops the cycle and returns only a fixed failed status and the stage
  (inspection or delivery). Raw exceptions, monitor handles, certificate
  metadata and provider response data are never returned.
- The delivery result is checked for its fixed event name and bounded counts.
  The cycle does not reinterpret provider confirmation, append receipts or
  retry delivery itself; those remain the leased consumer and durable queue's
  responsibility.
- close() rejects new cycles but allows an already-running synchronous cycle
  to finish. It does not close monitors, database pools, schedulers or the
  consumer; the host owns and closes those resources in its shutdown order.
- status_snapshot() exposes only aggregate monitor count, run/failure counters
  and lifecycle flags.

This is a lifecycle-aware one-shot coordinator, not a scheduler. A host may
call it from a reviewed cron, service loop or platform scheduler, and must
supply one trusted RequestDeadline for the complete inspection-and-delivery
pass. Production still requires explicit scheduler ownership, worker
concurrency limits, approved alert routing, certificate inventory/retention,
provider idempotency, security review and operational UAT. Tests use fake
monitors, a fake monotonic deadline and an in-memory consumer only; no
certificate, endpoint, provider, credential or live station data is used.


## Persistent certificate-monitor inventory and retention metadata (opt-in)

Migration 0017 adds a PostgreSQL inventory for synthetic certificate monitors.
The module backend/postgres/certificate_inventory.py exposes
SyntheticCertificateMonitorInventory as a caller-owned registry and due-work
lease contract.

- Registration accepts only an opaque monitor handle, one of the fixed
  inspection kinds (server_tls, client_ca_bundle, client_certificate), a
  30-second–24-hour interval and a 1–365 day retention policy.
- Exact duplicate registration is idempotent; conflicting reuse of a handle
  fails closed. Policy changes advance a revision and are rejected while a
  worker holds a live lease.
- claim_due() leases at most 128 due monitors using FOR UPDATE SKIP LOCKED.
  Leases are 5–600 seconds, carry a generation and random token, and expired
  leases can be reclaimed without allowing the previous worker to complete.
- complete() requires the current token/generation. Success schedules the
  next inspection using the configured interval; failure accepts only a
  bounded 1–3600 second retry delay. Disabling a monitor invalidates any
  outstanding lease; re-enabling makes it due immediately.
- Inventory rows are tombstoned rather than deleted. An append-only metadata
  event records registration, policy revisions, enable/disable, claim,
  reclaim, completion and retry scheduling. Events contain no actor, tenant,
  endpoint, certificate identity, serial, fingerprint, PEM, private key or
  provider response.
- retention_days is policy metadata for the host's handling of any external
  certificate artefacts. The registry itself stores no certificate artefacts
  and does not delete inventory or append-only audit events. Production
  archival, legal retention and purge schedules require separate approval.
- The module starts no scheduler, thread, network client, inspector or alert
  provider. A host must explicitly claim due rows, map each fixed inspection
  kind to a trusted inspector, and complete the lease with the exact token and
  generation. Only synthetic monitor handles and disposable PostgreSQL schemas
  are used in tests.

This closes the persistent inventory/registration and bounded due-work lease
contract. It does not establish production certificate issuance, inventory
discovery, external artefact retention, archival, automated rotation or service
readiness.



## Inventory-backed certificate-health cycle (opt-in)

The module `backend/postgres/certificate_health_cycle.py` now provides
`InventoryCertificateHealthCycle`, which connects migration 0017's
persistent due-work inventory to the durable certificate monitor and the
existing leased transition consumer.

- The host constructs the inventory, a trusted `monitor_factory`, and the
  existing delivery consumer, then calls `run_once(deadline=...)` from its
  own scheduler. Construction is inert; no thread, timer, listener, inspector
  or provider is started.
- One shared monotonic deadline covers inventory claim, monitor execution,
  lease completion and the delivery batch. A cycle claims at most 128 due
  inventory rows using the inventory's PostgreSQL `SKIP LOCKED` lease.
- Each claim is validated against an exact fixed schema, including the opaque
  monitor handle, one of the three allowlisted inspection kinds, bounded
  interval/retention/revision/generation values and a canonical random lease
  token. Duplicate or malformed claims fail closed before invoking a factory.
- The host-supplied factory receives only `monitor_id`,
  `inspection_kind` and `interval_seconds`; the lease token is never passed
  to it. It must return a fresh `DurableCertificateHealthMonitor` configured
  with the same opaque handle, the trusted inspector selected for the fixed
  kind, and the durable transition outbox.
- A successfully persisted observation completes the exact inventory lease
  with its token and generation. A monitor/factory error, skipped or malformed
  result, or persistence failure schedules the configured bounded retry.
  Expired/replaced leases are reported as lease-lost and are never treated as
  completed. If a process stops after claiming but before completion, the
  inventory lease expires and another host invocation can reclaim it.
- After processing the claimed batch, the cycle invokes the existing delivery
  consumer once with a bounded 1–100 event limit. Delivery receipts, provider
  idempotency and dead-letter behavior remain owned by the existing consumer
  and queue; this coordinator does not duplicate those policies.
- The result contains aggregate counts and a fixed failure stage only. It
  exposes no monitor handles, lease tokens, certificate metadata, inspector
  exceptions or provider response bodies. `close()` rejects new cycles while
  allowing an in-flight synchronous cycle to finish.

The coordinator bounds inventory batches to 1–128, worker leases to 5–600
seconds and retry delays to 1–3600 seconds. The host remains responsible for
scheduler cadence, resource ownership, the trusted kind-to-inspector mapping,
and shutdown ordering. This is an explicit one-shot scheduler integration
contract, not an automatically running service or production certificate
controller.

Synthetic unit tests cover claim validation, kind mapping, successful
completion, persistence retry, inspection failure, factory failure, lease loss,
concurrent-cycle rejection and shutdown. PostgreSQL integration tests use
disposable schemas to verify that a claimed monitor is inspected and its lease
completed, and that failed persistence releases the lease into a bounded
retry schedule. No production certificate, endpoint, provider, credential or
live station data is used.
