# Shift cash correction v1 — synthetic reference

This focused Backend / Security / QA slice addresses the correction-policy
gap left by the [shift lifecycle](shift-close-api-v1.md). It permits one
append-only cash correction for a **closed, unapproved** shift. It does not
reopen a shift, edit the original close, change meter or stock facts, replace
approval, or implement a production accounting policy.

## Contract

Compose `shift_correction_api.application(StockStore(connection))` inside
[verified identity](verified-identity-adapter-v1.md) and outside the
[request telemetry](request-telemetry-v1.md) wrapper. This composition
preserves the existing stock, shift and dashboard read routes.

| Method | Path | Permission | Result |
| --- | --- | --- | --- |
| POST | /v1/stations/{station}/shifts/correct | shift:approve | 201 new correction; 200 exact replay |
| GET | /v1/stations/{station}/shifts/{shift_id}/correction | stock:read | 200 stored correction; 404 absent |

The POST requires JSON and an `Idempotency-Key` header:

```json
{"shift_id":"shift-001","corrected_collected_rupees":"600.00","reason":"cash_count_error"}
```

`corrected_collected_rupees` is a nonnegative decimal string with at most
two fractional digits. The reason is an allowlisted code:
`cash_count_error` or `entry_error`. No free-text reason, tenant, station,
actor, original amount, approval or stock change is accepted from the caller.
The verified principal supplies scope and actor; only supervisors can
correct, and viewers can read within their authorized station.

The stored fact includes the close ID, original and corrected collected
amounts, signed delta, reason, actor and UTC creation time. It never returns
the idempotency key. The original close and lifecycle snapshot remain
unchanged; consumers must explicitly read the correction and apply it as
separate evidence. A correction is not an approval or a new cash settlement.

A missing close returns 409 `shift_not_closed`; an approved shift returns
409 `shift_already_approved`; a second correction returns 409
`shift_already_corrected`. An unchanged amount returns 400
`unchanged_cash`. An exact replay by the same actor returns the original
fact even if approval subsequently occurred; a changed payload or actor
with the same key returns 409 `idempotency_conflict`. Authorization occurs
before payload validation. Missing authentication is 401; unauthorized
station or role is 403.

The correction and approval commands use the same SQLite write lock. Database
triggers require the matching close and original amount, reject correction
after approval, and reject correction updates/deletes. The original close,
ledger movements and lifecycle facts remain append-only. This slice does
not define a reopen, meter correction, repeated correction, reversal,
post-approval adjustment, cash payout, tax adjustment or correction approval
workflow.

## Verification

```sh
python -m unittest discover -s backend -p 'test_*.py' -v
```

Synthetic in-memory tests cover supervisor authorization, tenant/station
isolation, exact replay and conflicts, approval ordering, invalid amounts
and reasons, direct database guards, immutable original facts, route
compatibility and secret-safe telemetry. No network, real station data or
production credentials are used.

## PostgreSQL reference migration

`backend/postgres/migrations/0003_shift_cash_correction.sql` adds the
synthetic correction fact without editing the checksum-pinned 0001 ledger.
The 0003 number leaves 0002 available for the independently reviewed read
cursor migration in PR #12; this migration does not depend on 0002. Apply
migrations only to an isolated synthetic schema with the existing
`apply_migrations` runner.

The PostgreSQL fact is scoped by tenant/station/shift, references the close,
and stores the original and corrected paise, allowlisted reason, actor,
idempotency key and transaction timestamp. Its insert guard takes the same
station row lock as ledger writes, verifies the close and original amount,
rejects an approved or already-corrected shift, and preserves the original
close and stock facts. A new approval insert guard takes that same lock:
approval-first rejects a waiting correction; correction-first allows the
waiting approval after the correction commits. Update/delete triggers reject
mutation. Unique constraints enforce one correction per shift and one
idempotency key per station scope. These are database facts and guards, not a
PostgreSQL HTTP command adapter or an implementation of replay responses.

The disposable PostgreSQL tests use two connections and observe a real lock
wait for both approval/correction orderings. They also cover scope reuse,
original amount and close guards, allowlisted reasons, unchanged amounts,
uniqueness, append-only behavior and unchanged close/stock facts. The existing
migration runner test verifies all ordered migration versions and checksums.
Without `FUELOPS_POSTGRES_DSN`, these tests are skipped; CI supplies only
the ephemeral synthetic PostgreSQL service described in the
[ledger reference](postgres-ledger-v1.md).

Production adoption still requires a reviewed correction/reversal policy,
a PostgreSQL command adapter and idempotent replay contract, transaction
retry/deadlock policy, accounting and security review, UI integration,
operational audit retention and UAT. No production connection, deployment or
merge is part of this slice.


## PostgreSQL command adapter (synthetic)

`backend/postgres/correction_api.py` implements only the correction POST
and correction GET routes above against the migrated PostgreSQL facts. It is
an explicitly routed WSGI reference, not a fallback to the SQLite application.
Compose it inside the verified identity middleware and outside request
telemetry. The caller supplies one connection per worker, an isolated trusted
`search_path`, READ COMMITTED isolation and an idle connection at request
entry; the adapter never opens a connection or selects a database.

The command validates the same payload, reason, idempotency key and verified
principal as the SQLite reference. It takes `fuelops_lock_station` before
checking the replay key or lifecycle state. An exact same-actor replay returns
the original fact (200), including after approval; changed payload/actor
returns 409. A new correction requires a close, no approval, no prior
correction and a changed nonnegative amount. The database trigger remains
the final guard. The original close and stock facts are never changed. GET
is scoped by the verified tenant/station and returns no idempotency key.

`backend/postgres/test_postgres_correction_api.py` uses only disposable
synthetic schemas. It covers authorization and tenant isolation, validation,
new/replayed/conflicting commands, approval ordering, signed deltas, immutable
close/stock facts and a two-connection lock wait proving a concurrent exact
replay observes the committed fact. The PostgreSQL CI job supplies the
explicit test DSN; without it these tests are skipped.

This adapter does not implement a production gateway, connection pool,
accounting review, correction reversal, UI integration, deployment or UAT.
No production credentials or live data are used.

## Bounded transaction retry (synthetic)

The PostgreSQL correction **command** owns a top-level transaction on an idle
worker connection. `backend/postgres/transaction_retry.py` retries the
whole command at most three times only for PostgreSQL serialization failure
(`40001`) or deadlock victim (`40P01`). Each failed transaction is rolled
back before a bounded 10 ms / 20 ms delay; the next attempt reacquires the
station lock and rechecks the idempotency key, close and approval state.
A successful replay therefore returns the original fact rather than inserting
a second correction. Exhaustion returns 503 `transaction_retry_exhausted`
without exposing driver details. Domain errors, lock timeout (`55P03`),
connection/transport errors and unknown commit outcomes are **not** retried.
The read route is not retried. A non-idle connection is rejected before work
starts, rather than retrying a savepoint inside a caller-owned transaction.

Driver-independent tests cover operation- and commit-time aborts, both
allowlisted SQLSTATEs, exhaustion, non-retryable errors, and the idle boundary.
The disposable PostgreSQL test injects one server-side `40001` and proves the
retried command creates exactly one correction and exact replay returns it.
This is a bounded synthetic reference policy, not a production pool, retry
budget, alerting, backpressure or ambiguous-commit recovery design.


## Verified correction gateway composition (synthetic)

`backend/postgres/correction_gateway.py` composes request telemetry outside
verified identity and the two explicitly routed PostgreSQL correction paths.
The injected `connection_scope()` is a trusted context-manager factory, not
a pool or a request-selected DSN/schema. Route/method and verified
station/permission checks run before acquisition; the adapter repeats
authorization at its own boundary. The bounded JSON response is consumed
and closed inside the lease, including on exceptions. The provider owns
connection configuration, idle/read-committed state and release; it must
supply a trusted fixed search path and must not derive database selection from
request data. No fallback to SQLite or arbitrary streaming is supported.

Driver-independent tests prove 401/403/404/405 and invalid identifiers do not
acquire a lease, spoofed principals are ignored, the response is consumed
before release, exceptions release the lease, and telemetry remains
secret-safe. The disposable PostgreSQL test proves verified POST, exact
replay, scoped GET, one stored fact and release of each connection; a denied
request acquires none. This is a synthetic composition contract only.
Production pool sizing, timeouts, backpressure, gateway/server configuration,
operational audit retention, accounting/security review and UAT remain open.
No production credentials, live data, deployment or merge are used.


## Offline dashboard evidence (synthetic)

The static [web dashboard](web-dashboard-v1.md) projects correction evidence
separately from the original close. Its fixture contains two stations with the
same shift and correction IDs but different signed deltas, plus uncorrected
and open shifts. The correction panel displays original and corrected cash,
signed delta, corrected cash variance, allowlisted reason, actor and UTC time.
The original collected cash, original variance, lifecycle state and approval
remain unchanged. Missing evidence is explicitly cleared on every selection.

The fixture validator rejects correction without a close, mismatched original
cash, unchanged/negative/unsafe amounts, invalid reason/actor/UTC time, and
invalid IDs. This is an offline, read-only projection, not an API integration,
command UI, authorization boundary, accounting policy or production data path.
The authenticated web preview in PR #11 remains independent. No live data,
credentials, merge or deployment are used.


## Authenticated read-only correction preview (synthetic)

The opt-in [correction preview](../web/correction-preview.html) is separate
from the offline fixture dashboard and does not depend on the open web read
preview in PR #11. It issues exactly one same-origin GET to
`/v1/stations/{station}/shifts/{shift_id}/correction` after an explicit
operator selection. It does not issue correction commands, accept tenant or
actor selection, attach or store credentials, or infer lifecycle/settlement
state. A trusted same-origin identity/session gateway is a prerequisite.

The client validates station/shift scope, tenant, fact ID, fixed-point original
and corrected cash, signed delta consistency, allowlisted reason, actor and
UTC timestamp before rendering. SQLite supplies a numeric `close_id`;
PostgreSQL v1 links the close through its scoped tenant/station/shift key and
therefore displays “Scoped shift close” when no numeric close ID is present.
The original close and correction remain separate evidence. Only the
contractual JSON 404 `correction_not_found` means no correction; an unknown
route, malformed response, 401, 403, 503 or transport failure clears evidence
and fails closed. Scope edits abort pending work and clear previously rendered
facts; a generation guard prevents stale responses from repainting a new scope.

For a local synthetic preview, serve `web/` on loopback and route the API
through a trusted same-origin synthetic gateway. Do not use production
credentials or live station data. Run the Node contracts with:

```sh
node --test web/*.test.mjs
```

The tests use injected in-memory responses only and cover positive/negative
deltas, scope and schema validation, 404 semantics, authentication and
authorization failures, stale requests, accessible status and the GET-only
surface. Browser/device UAT, production gateway/session configuration,
accounting/security review and audit retention remain outstanding. No live
connection, merge or deployment is part of this slice.


## Loopback same-origin preview host (synthetic)

`backend/postgres/synthetic_preview_host.py` composes the four allowlisted
preview assets with the existing verified PostgreSQL correction gateway.
It is a **synthetic reference**, not a production server, session store or
deployment configuration. Only GET is exposed; command routes are rejected
before session resolution or connection acquisition. Static paths are an
exact allowlist, not a directory server. Responses use no-store, nosniff,
no-referrer and a same-origin CSP.

The injected resolver maps an opaque `fuelops_preview_session` ID to a token
that the existing verifier authenticates. Caller-supplied Authorization,
principal and cookie headers are not forwarded as identity. The host rejects
missing, malformed, duplicate or unresolved session IDs; the correction
gateway still enforces verified station/role/tenant scope before leasing a
connection. No session issuance, real token, credential storage, TLS,
rotation or production session policy is implemented. A real deployment
must supply a reviewed session boundary and secure cookie policy.

`backend/postgres/test_synthetic_preview_host.py` starts an ephemeral
127.0.0.1 WSGI server and uses HTTP requests against the actual static
assets and session boundary. Driver-independent tests cover the static
allowlist, security headers, GET-only surface, spoofed Authorization,
duplicate/malformed sessions and verified identity. The PostgreSQL test
uses a disposable schema and the real correction gateway to prove a
same-origin GET returns the scoped immutable fact, another tenant sees
404, missing evidence is distinct from authentication failure, commands
are denied before a lease, and every acquired connection is released.
Only synthetic IDs and facts are used; no external network or live data
is involved. This is HTTP integration coverage, **not** browser/device UAT.

```sh
python -m unittest discover -s backend -p 'test_*.py' -v
node --test web/*.test.mjs
```

Browser/device UAT, production session/gateway configuration, accounting and
security review, audit retention and deployment remain outstanding.


## Synthetic Chromium browser smoke (not production UAT)

The focused browser workstream exercises the actual correction preview in
headless Chromium against the loopback-only host and a disposable PostgreSQL
schema. `backend/postgres/browser_preview_fixture.py` refuses any DSN other
than the loopback `fuelops_test` database and creates/drops a unique schema.
It seeds only synthetic station, shift, actor and correction facts. The
browser receives an opaque synthetic session cookie; no production session,
credential, database, external URL or command is used.

`web/browser/correction-preview.browser.mjs` verifies the real HTML/module/CSS
composition, CSP, browser form validation, accessible status, authenticated
read, immediate evidence clearing on scope edits, 401/403/404 distinctions,
tenant isolation and GET-only requests. The fixture includes both positive
and negative correction deltas in the same authorized scope. The browser
submits the negative fact by keyboard, verifies its signed amount and reason,
and injects a synthetic 503 after valid evidence to prove the preview clears
rather than retaining stale facts. The browser and fixture are closed
even on failure. CI installs pinned Playwright and Chromium in a dedicated
job with an ephemeral PostgreSQL service:

```sh
npm install --prefix web/browser --no-save --no-package-lock playwright@1.49.1
web/browser/node_modules/.bin/playwright install --with-deps chromium
# From the repository root, with the disposable loopback fuelops_test DSN:
node --test web/browser/correction-preview.browser.mjs
```

This is an automated synthetic Chromium smoke, not device/browser UAT,
accessibility certification, production session configuration, accounting
or security approval, audit retention, deployment or merge.


## Bounded synthetic connection leases and backpressure

`backend/postgres/connection_pool.py` provides an optional, bounded
`SyntheticConnectionPool` lease factory for the verified correction gateway.
It is the next reference boundary after the injected connection scope and
bounded transaction retry; it is **not** a production pool or a deployment
configuration.

The trusted factory supplies connections with a fixed synthetic DSN,
isolated trusted `search_path`, READ COMMITTED isolation and its own bounded
connect timeout. The pool accepts no request-selected connection parameters.
Its configured maximum includes idle, leased and in-progress connections;
waiters have a finite capacity-acquisition deadline. An exhausted, closed or
unavailable pool returns a bounded 503 error without driver details. The
gateway checks verified route/station/permission before attempting a lease.
Only open, unbroken, transaction-idle connections are reused. Exceptions,
non-idle or broken connections discard the lease; close wakes waiters,
closes idle connections and lets active leases drain before closing them.
The timeout bounds capacity waiting, not connection establishment; the
factory must bound connection establishment separately.

```python
pool = SyntheticConnectionPool(trusted_synthetic_connect, max_size=2,
                               acquire_timeout=0.25)
app = correction_gateway.application(pool.lease, verifier, issuer, audience, emit)
# On shutdown:
pool.close()
```

Driver-independent tests cover configuration bounds, exclusive reuse,
saturation and wakeup, shutdown, failed factory calls, non-idle/broken
connection disposal, authorization before acquisition and secret-safe 503
telemetry. The disposable PostgreSQL tests prove a single real backend
connection is reused across verified POST/replay/GET, saturation does not
acquire another connection, and a non-idle lease is discarded. Only synthetic
schemas and facts are used. Production sizing, connect/statement/lock
timeouts, backpressure and retry budgets, health checks, monitoring,
session/gateway configuration, audit retention, accounting/security review
and UAT remain open. No production connection, credentials, merge or
deployment is part of this slice.


## Bounded transaction-local lock and statement waits (synthetic)

The correction command and read adapter set fixed transaction-local
PostgreSQL bounds on every transaction: `lock_timeout=1000ms` and
`statement_timeout=5000ms`. The settings are applied with
`set_config(..., true)` inside the transaction, not to the pooled session;
they are neither request-selected nor a production tuning recommendation.
Each retry attempt reapplies them before reacquiring the station lock.

SQLSTATE `55P03` fails closed as 503 `transaction_lock_timeout` and
`57014` as 503 `transaction_statement_timeout`. Neither is retried.
The existing retry allowlist remains only `40001` and `40P01`; unknown
commit outcomes and transport failures remain non-retryable. Reads use one
bounded transaction and are never retried. The limits bound individual
statements/lock waits, not total request duration, connection establishment,
or a production end-to-end deadline. A trusted factory must still bound
connection establishment separately.

Driver-independent tests prove transaction-local configuration on every
attempt and read, no retry or driver-detail exposure for timeout states, and
the idle connection boundary. Disposable PostgreSQL tests hold the station
lock to prove a 503 with no correction, inject a server-side slow statement
to prove cancellation and rollback, then release/retry explicitly and create
exactly one correction. Only synthetic facts and isolated schemas are used.
Production timeout sizing, request deadlines, connection establishment,
monitoring, audit retention, security/accounting review and UAT remain open.

## Cooperative request deadline budget (synthetic)

The verified correction gateway creates one trusted monotonic request budget
(default 10 seconds, configurable at composition from greater than 0 to 30
seconds) **after** route, identity and station/permission checks. The same
`RequestDeadline` is passed to the connection scope and correction adapter.
A deadline-aware scope must accept `deadline=`; the synthetic pool bounds
capacity waiting by the smaller of its acquisition timeout and the remaining
request budget. It also checks the budget after a trusted factory returns,
discarding a connection obtained too late. The factory still owns a separate
connect timeout: this cooperative budget cannot interrupt a blocking connect,
driver call, commit or network transport.

Each command attempt/read checks the remaining budget before starting, tightens
transaction-local lock/statement limits to the remaining milliseconds, and
checks again before commit. Retry delays are not started when they cannot fit
in the remaining budget. Exhaustion returns 503 `request_deadline_exceeded`
without driver details; an expired in-flight operation is rolled back before
commit. A successful commit is not reclassified after the fact, because its
outcome could be ambiguous. The existing SQLSTATE retry allowlist and
transaction-local timeout mapping are unchanged.

Driver-independent tests cover configuration, sub-millisecond expiry, SQL
budget tightening, pre-commit expiry, retry delay suppression, bounded pool
waiting, authorization-before-budget/acquisition and secret-safe 503 telemetry.
The disposable PostgreSQL pool test proves a shorter request budget wins over
capacity waiting without opening another connection or executing SQL. Only
synthetic claims and isolated schemas are used. Production deadline propagation,
connect/transport cancellation, sizing, monitoring, session/gateway
configuration, audit retention, accounting/security review and UAT remain open.


## Deadline-aware synthetic connection establishment

`SyntheticPostgresConnect` is the next reference boundary after the
cooperative request budget. The pool passes the same trusted `deadline=`
to its connection factory, including on a new connection reservation. The
factory accepts only a loopback `fuelops_test` URL, a fixed validated
`fuelops_*` schema and a configured 2–30 second libpq
`connect_timeout`. It supplies the fixed search path as a connection option;
no request can select a DSN, schema, timeout or option.

libpq uses integer seconds and treats a timeout below two seconds as two
seconds. The factory therefore refuses a new connection when less than two
whole seconds remain rather than rounding the budget up. Otherwise it passes
the smaller of the configured timeout and the whole seconds remaining.
The pool checks the deadline again after connect returns and discards a late
connection. Existing idle leases can still be used with a shorter budget.
Factory `ApiError` responses preserve `request_deadline_exceeded`; other
connection failures remain secret-safe `connection_unavailable` responses.

Driver-independent tests cover target/schema/configuration rejection, fixed
connection options, timeout tightening, pre-connect refusal, reservation
release, late-return disposal and secret-safe driver failures. The disposable
PostgreSQL test proves the factory opens only the isolated schema at READ
COMMITTED and refuses a sub-two-second new connection before SQL. This is
bounded connection establishment for the synthetic reference, **not** hard
cancellation of a blocking driver, commit or transport operation. Production
deadline propagation, connection/transport cancellation, sizing, monitoring,
session/gateway configuration, audit retention, accounting/security review
and UAT remain open. No production connection, credentials, merge or
deployment is part of this slice.


## Deadline-triggered SQL cancellation (synthetic)

The next boundary after bounded connection establishment is cancellation of
a blocking **statement** within a correction transaction. When a trusted
request deadline is present, `backend/postgres/deadline_cancellation.py`
starts one watchdog for the transaction's SQL work. At expiry it invokes
psycopg's thread-safe `cancel_safe(timeout=1.0)`. The watchdog is cancelled
and joined before the transaction context can commit or the connection lease
can be released. If it fires, the transaction fails closed with 503
`request_deadline_exceeded` and rolls back; the cancellation is never retried.
No watchdog is used without a deadline.

This is deliberately **not** a hard connection, commit or transport deadline.
Connection establishment remains separately bounded; commit is not cancelled
because its outcome can be ambiguous. A failed cancellation or broken
transport may still delay return until the driver unblocks. No late watchdog
may target a subsequent transaction or pooled lease. Existing SQLSTATE timeout
mapping and retry allowlist remain unchanged.

Driver-independent tests exercise cancellation, rollback, no late cancellation
and no retry. A disposable PostgreSQL test deliberately lengthens the
transaction-local statement timeout, blocks in `pg_sleep`, and proves the
request watchdog cancels the server statement, returns 503, leaves no
correction and permits an explicit subsequent command. Only synthetic facts
and isolated schemas are used. Production transport cancellation, deadline
propagation, monitoring, session/gateway configuration, audit retention,
accounting/security review and UAT remain open. No production connection,
credentials, merge or deployment is part of this slice.


## Explicit recovery from an ambiguous commit (synthetic)

The next correction boundary is **unknown commit outcome**, not automatic
transport retry or cancellation. A command body may finish and PostgreSQL may
commit, while the client loses the COMMIT acknowledgement. The adapter cannot
safely report either success or rollback from that observation.

`run_command_transaction` distinguishes the transaction-exit/commit phase
from statement execution. A SQLSTATE class `08` or a driver failure that
leaves the connection broken, closed or UNKNOWN during that phase closes the
connection and returns 503 `commit_outcome_unknown` without driver details.
It does **not** retry the command, cancel COMMIT, infer a rollback, or issue a
new idempotency key. Serialization/deadlock aborts remain the only automatic
retry cases; statement/lock timeouts retain their existing mapping.

Recovery is an explicit operator/client action: acquire a fresh trusted
connection and replay the **identical** station, shift, payload, actor and
`Idempotency-Key`. If the original commit succeeded, the station lock and
idempotency record return the original fact (200), including after approval;
if it did not, the normal lifecycle checks determine whether a new fact can be
created (201). A changed payload/actor with the same key remains 409. Never
blindly retry with a new key or treat 503 as proof of rollback. If the
connection remains unavailable, the outcome remains unknown.

Driver-independent tests prove commit-phase classification, no retry, no
driver-detail exposure and connection disposal, while pre-commit transport
errors and non-transport commit errors are not mislabeled. A disposable
PostgreSQL test commits one synthetic correction, injects a lost
acknowledgement after the real commit, verifies the 503 and closed connection,
then explicitly replays on a fresh connection and observes exactly one fact.
This is a synthetic recovery contract, not production transport cancellation,
automatic reconciliation, accounting approval, monitoring, session/gateway
configuration, audit retention, UAT or deployment. No production connection,
credentials or live data are used.


## Explicit read-only reconciliation of an ambiguous commit (synthetic)

The next documented boundary is **observing a committed correction**, not
automatic command retry or a production reconciliation service:

| Method | Path | Permission | Result |
| --- | --- | --- | --- |
| GET | /v1/stations/{station}/shifts/{shift_id}/correction/outcome | shift:approve | 200 committed fact; 404 not observed |

Supply the original `Idempotency-Key` header on the GET over a fresh trusted
connection after `commit_outcome_unknown`. The verified principal supplies
tenant, station authorization and actor. The lookup is scoped by tenant,
station and key, and returns the immutable fact only when its shift and actor
match the request. A different shift/actor using the same scoped key returns
409 `idempotency_conflict`; an invalid key returns 400. The key is never
returned, placed in the URL, or emitted by request telemetry. The existing
stock-read correction route remains separate; outcome lookup requires
`shift:approve`, not viewer access.

A 200 is evidence that the fact was committed. A 404
`correction_outcome_not_found` means only **not observed**: it is not proof
of rollback, permission to issue a new key, or a reason to automatically
retry. An in-flight commit, unavailable connection or failed lookup can leave
the outcome unknown. If the fact is observed, compare its immutable amount
and reason to the original command before treating it as the intended result.
If it is not observed, the existing explicit same-key replay policy and
current lifecycle checks still apply. This route never writes, takes a
command lock, cancels COMMIT, or changes close, approval or stock facts.

The verified gateway applies the same authorization-before-lease, request
deadline, bounded read transaction and secret-safe telemetry contracts.
Disposable PostgreSQL tests cover missing evidence, actor/shift/tenant
conflicts, approval-after-commit, exact fact equality, no mutation and
lost-acknowledgement recovery on a fresh connection. Driver-independent gateway
tests cover pre-acquisition authorization and fixed route telemetry.
Only synthetic claims and isolated schemas are used. Automatic reconciliation,
production monitoring/transport cancellation, session configuration, audit
retention, accounting/security review, UAT and deployment remain open.

## Explicit outcome observation in the synthetic preview

The opt-in [correction preview](../web/correction-preview.html) also exposes
the read-only ambiguous-commit outcome lookup. This is an explicit supervisor
action, not a command, automatic replay, rollback inference or reconciliation
service. Select the same station/shift and enter the **original**
`Idempotency-Key` in the password-style field. The client sends it only in
the `Idempotency-Key` header on a same-origin GET; it is never put in the
URL, form serialization, response, storage, telemetry or status text. The
trusted session still supplies the actor and tenant. The key field is cleared
when scope changes, and editing it clears prior evidence and aborts stale work.

A 200 displays the immutable fact separately from the original close. A
contractual 404 is displayed as **Outcome not observed. Commit remains
unknown.** It is not proof of rollback or permission to use a new key. A 409
is a key/shift/actor conflict; 401, 403, malformed responses, other 404s and
503 fail closed. The operator must compare the observed amount and reason
with the original command. The preview cannot issue or replay a correction.

Driver-independent Node contracts cover header-only key handling, validation,
scope/fact validation, absence/conflict/error distinctions, stale response
suppression and non-serialization of the key. The loopback Chromium/PostgreSQL
fixture adds a synthetic supervisor session and verifies viewer denial,
committed observation, not-observed, conflict, tenant isolation, scope/key
clearing, native validation and GET-only requests. The HTTP host test verifies
authorization before lease, header forwarding, no key in telemetry and no
additional correction facts. Only synthetic keys, claims and disposable
schemas are used. Production session configuration, automatic reconciliation,
audit retention, accounting/security review and UAT remain outstanding.


## Manual intended-command comparison in the synthetic outcome preview

The outcome preview now requires the operator to enter the original command's
**corrected collected cash** (canonical nonnegative fixed-point rupees, two
fractional digits) and allowlisted **reason**, in addition to the original
idempotency key and scope. These values are local comparison inputs, not API
parameters, credentials, stored data or a new command. The browser sends only
the existing key header on the same-origin GET.

A committed fact is rendered as matching only when its corrected amount and
reason exactly equal the intended command. A mismatch clears evidence and
reports that the committed correction differs; it is not treated as successful
recovery. Missing/invalid expectations, malformed facts, conflicts, absence,
authentication/authorization failures and stale responses fail closed. Scope
edits clear the key and both expectations; edits to any input invalidate prior
evidence and cancel pending work. The original close, lifecycle, approval and
stock remain separate and unchanged.

Synthetic Node and Chromium contracts cover exact positive/negative amounts,
amount/reason mismatch, invalid input, stale work, clearing, header-only key
handling and GET-only behavior. This is explicit manual comparison, not
automatic reconciliation, rollback inference, command replay, accounting review,
production session configuration, audit retention or UAT. No live data,
production connection, merge or deployment is part of this slice.


## One-shot synthetic read-only reconciliation after an unknown commit

The verified PostgreSQL correction gateway now offers an **opt-in synthetic**
`reconcile_unknown=True` composition for the next documented recovery
boundary. The default remains the explicit 503 `commit_outcome_unknown`
contract. This is not automatic command retry or a production reconciliation
service.

When (and only when) a validated correction command loses its COMMIT
acknowledgement, the gateway lets the original lease exit and discard the
closed connection, then makes **one** read-only outcome observation on a fresh
trusted lease under the same request deadline and verified principal. It
never replays the POST, takes the command lock, cancels COMMIT, issues a new
key, or infers rollback. A committed fact is returned as 200 only when its
scoped shift, actor, corrected amount and reason match the original validated
command. A conflicting key/fingerprint returns 409 `idempotency_conflict`.
Absence, deadline/capacity/connection failure, or a non-fresh lease remains
503 `commit_outcome_unknown`; no driver details or key are exposed.

```python
app = correction_gateway.application(
    pool.lease, verifier, issuer, audience, emit,
    reconcile_unknown=True,
)
```

Driver-independent gateway tests prove opt-in behavior, release-before-fresh
acquisition, one command/one observation, matching and mismatched fingerprints,
absence/failure semantics, same-connection rejection and secret-safe telemetry.
The disposable PostgreSQL test commits one synthetic correction, injects a
lost acknowledgement, observes it on a distinct backend connection and proves
exactly one fact exists. Only synthetic claims and isolated schemas are used.
Production reconciliation orchestration, transport/commit cancellation,
monitoring, session/gateway configuration, audit retention, accounting/security
review and UAT remain outstanding. No production connection, live data, merge
or deployment is part of this slice.


## Bounded synthetic reconciliation monitoring

The opt-in one-shot recovery path emits one additional best-effort
`correction_reconciliation` event after an ambiguous command commit. It
contains only the server-generated `request_id` and a fixed outcome:
`matched`, `conflict`, `not_observed`, `unavailable` or `non_fresh`.
The ID correlates with the existing `http_request` event and response header;
caller-supplied IDs are overwritten at the telemetry boundary. No station,
tenant, actor, shift, amount, key, SQLSTATE, driver message or exception text is
included. No event is emitted when opt-in reconciliation is disabled or no
ambiguous commit occurred.

The signal is not an audit record, a durable delivery guarantee, a production
monitoring/alerting system or permission to retry. Sink failure cannot change
the command response. Driver-independent tests cover every fixed outcome,
correlation, no signal on the default path, secret-safe payloads and sink
failure; the disposable PostgreSQL lost-acknowledgement test verifies the
matched signal alongside the HTTP event. Only synthetic facts and isolated
schemas are used. Production monitoring, reconciliation orchestration,
transport/commit cancellation, audit retention, session/gateway configuration,
accounting/security review and UAT remain outstanding. No production connection,
credentials, live data, merge or deployment is part of this slice.


## Bounded synthetic reconciliation alert policy

The next documented monitoring boundary is a **process-local synthetic
reference**, not production alerting or audit retention.
`backend/postgres/reconciliation_monitor.py` consumes only the fixed
reconciliation outcome, never the request, key, scope, actor, amount or
exception. The optional `reconciliation_monitor=` gateway composition is
independent of the existing best-effort reconciliation and HTTP events:

```python
from postgres.reconciliation_monitor import ReconciliationMonitor

monitor = ReconciliationMonitor(emit, threshold=3, window_seconds=60)
app = correction_gateway.application(
    pool.lease, verifier, issuer, audience, emit,
    reconcile_unknown=True, reconciliation_monitor=monitor,
)
```

The monitor uses one monotonic, process-local tumbling window (anchored at
the first adverse outcome), fixed counters for `conflict`,
`not_observed`, `unavailable` and `non_fresh`, and a threshold of
1–1000 within a greater-than-zero, at-most-3600-second configured window.
`matched` and unknown outcomes do not count. Counters saturate at the
threshold and emit at most one `correction_reconciliation_alert` per adverse
outcome per window. The alert contains only `event`, `outcome`, `count`
and `window_seconds`; it has no request ID, key, tenant, station, actor,
shift, amount, SQLSTATE or driver detail. A failed, invalid or regressing
clock does not create an alert. The lock protects concurrent observations,
and the sink is called outside the lock. Sink/monitor failure cannot alter
the API response.

This is not durable delivery, cross-worker aggregation, paging, a production
monitoring or alerting system, an audit record, an automatic retry or permission
to infer rollback. Production design still requires reviewed thresholds,
window/clock and backpressure policy, secure structured delivery, health
checks, alert routing, access controls, retention and audit separation.
Driver-independent tests cover configuration, threshold/window boundaries,
fixed secret-safe payloads, saturation, concurrent observations, clock/sink
failure, opt-in gateway behavior and unchanged responses. Only synthetic claims
and facts are used; no production connection, credentials, live data, merge
or deployment is part of this slice.


## Synthetic append-only reconciliation audit evidence

The next security boundary after process-local alerting is a **synthetic,
best-effort PostgreSQL evidence sink** for one-shot reconciliation outcomes.
Migration `0004_reconciliation_audit.sql` adds an append-only table with a
server-generated 32-hex-character request ID, a fixed outcome and a database
timestamp. A primary key prevents duplicate request IDs; update/delete triggers
reject mutation. An observed-at index supports future reviewed retention/export
work, but this slice does not implement deletion, archival, retention periods,
access controls or production audit policy.

`backend/postgres/reconciliation_audit.py` accepts exactly the bounded
`correction_reconciliation` event schema. It rejects extra fields, invalid IDs
and outcomes before acquisition, then uses a separate trusted connection
lease and the **same** request deadline for a bounded transaction. An identical
request-ID/outcome replay is a no-op; a different outcome for the same ID is
rejected. The gateway invokes the optional `reconciliation_audit=` sink only
after command and observation leases have exited. Audit failure or deadline
exhaustion cannot change the command response, authorize retry or imply that
an unknown commit rolled back. Telemetry and the process-local monitor remain
independent.

```python
from postgres.reconciliation_audit import SyntheticReconciliationAudit

audit = SyntheticReconciliationAudit(pool.lease)
app = correction_gateway.application(
    pool.lease, verifier, issuer, audience, emit,
    reconcile_unknown=True, reconciliation_audit=audit,
)
```

Only the fixed event name, server-generated request ID and allowlisted outcome
are accepted. No key, tenant, station, shift, actor, amount, SQLSTATE, driver
message or caller-selected identifier is stored. The request ID correlates with
existing HTTP/reconciliation telemetry, but is not a substitute for a reviewed,
access-controlled audit trail. The same deadline bounds acquisition and SQL;
no audit is attempted after expiry. The separate transaction may fail or have
an ambiguous commit, and the gateway deliberately does not retry the command
or claim audit delivery. Production retention, archival, access controls,
monitoring/routing, session/gateway configuration, accounting/security review
and UAT remain outstanding.

Driver-independent tests cover exact schema validation, duplicate/conflicting
IDs, deadline-before-acquisition, lease ordering, opt-in behavior and sink
failure without response changes. Disposable PostgreSQL tests prove persistence,
idempotent replay, conflict rejection, database checks and append-only guards.
Only synthetic IDs and disposable schemas are used; no production connection,
credentials, live data, merge or deployment is part of this slice.

## Read-only observation of an ambiguous synthetic audit commit

The next bounded security boundary is the audit sink's **own** ambiguous
COMMIT acknowledgement. The correction response has already been determined;
this does not change command recovery or make audit delivery mandatory.

When the append transaction reports 503 `commit_outcome_unknown`, the
failed lease exits and is discarded. Under the **same** request deadline,
the sink acquires one fresh trusted lease and performs one bounded read of
the immutable request ID. It returns observed success only if the stored
outcome exactly matches the validated event. A different outcome is a
conflict; absence, expiry, a non-fresh lease or a failed read remains unknown.
The INSERT is never replayed, no new request ID is generated, and absence is
not proof of rollback. The gateway still treats every audit failure as
best-effort and does not alter the correction response.

Driver-independent tests cover release-before-fresh-acquisition, one write and
one read, exact outcome matching, absence/conflict, same-connection rejection,
deadline exhaustion and non-ambiguous failure. The disposable PostgreSQL test
commits one synthetic audit fact, injects a lost acknowledgement, observes
it on a distinct backend connection and verifies exactly one immutable row.
This is not guaranteed delivery, production retention, archival, access control,
monitoring or a production audit policy. Only synthetic IDs and disposable
schemas are used; no live data, production connection, merge or deployment
is part of this slice.



## Synthetic commit-phase cancellation and unknown outcomes

The next bounded transport/commit boundary is a **synthetic, best-effort**
COMMIT watchdog for the PostgreSQL command transaction. Statement
cancellation remains separate: its watchdog is cancelled and joined before
COMMIT begins. Only after the command body completes does
`cancel_commit_at_deadline` arm against the **same** monotonic request
deadline. The transaction context then owns COMMIT.

If the commit watchdog fires, the driver receives one bounded
`cancel_safe(timeout=1.0)` request. The watchdog is joined before the
connection can be released; the connection is closed/discarded and the command
returns 503 `commit_outcome_unknown` without retry, even if the driver reports
success or cancellation fails. A cancellation request can race a committed
transaction; it is **not** proof of rollback. Only explicit same-key
observation/replay on a fresh trusted lease may resolve the outcome. A
serialization/deadlock abort received before the watchdog fires retains the
existing bounded retry policy. No watchdog can target a later pooled lease.

Driver-independent tests cover a blocked commit, cancellation failure, no
retry, successful-return ambiguity, body failure before arming and no late
cancellation after lease reuse. A disposable PostgreSQL test installs a
synthetic deferred constraint trigger that blocks at COMMIT, verifies the
request deadline cancels it, closes the connection and returns unknown without
replay. A fresh read observes the fixture state only; absence is not promoted
to a rollback guarantee. This is not a hard transport deadline: a broken or
uninterruptible driver may outlive the cancellation timeout. Production
transport cancellation, gateway/session configuration, monitoring, audit
retention, accounting/security review and UAT remain outstanding. Only
synthetic claims and disposable schemas are used; no production connection,
live data, merge or deployment is part of this slice.


## Read-only cross-worker synthetic reconciliation aggregation

The next bounded monitoring boundary is a **synthetic, read-only** aggregation
of the existing append-only reconciliation audit facts. The process-local
monitor cannot see other workers; `SyntheticReconciliationAggregate` queries
committed facts in the shared trusted schema instead. It is deliberately not
wired into an HTTP route, scheduler, paging service or command response.

```python
from postgres.reconciliation_aggregate import SyntheticReconciliationAggregate

aggregate = SyntheticReconciliationAggregate(
    pool.lease, threshold=3, window_seconds=60,
)
candidates = aggregate.alerts(deadline=deadline)
```

The trusted configuration validates a threshold of 1–1000 and a window greater
than zero and at most 3600 seconds. One deadline-bound read transaction uses
PostgreSQL `transaction_timestamp()` and the existing observed-at index to
count only committed `conflict`, `not_observed`, `unavailable` and
`non_fresh` facts within the database-time window. `matched`, older and
future facts do not count. Results are validated, deterministically ordered and
saturated at the threshold; candidates contain only the fixed event name,
outcome, threshold count and configured window. No request ID, key, tenant,
station, actor, shift, amount, SQLSTATE or driver detail is selected or emitted.

This closes the process-local visibility gap for **synthetic** shared audit
facts only. Repeated observations may return the same candidate; no deduplication,
durable delivery, routing, paging, retention, access control, production
monitoring or production audit guarantee is implied. A failed read or expired
deadline fails closed and cannot change a correction response. Driver-independent
tests cover configuration, deadline-before-acquisition, fixed result validation,
bounded output and read-only SQL; disposable PostgreSQL tests prove two separate
synthetic worker sinks aggregate only committed in-window facts without exposing
request identities. Only synthetic claims, IDs and isolated schemas are used;
no production connection, live data, merge or deployment is part of this slice.


## Synthetic cross-worker reconciliation alert claims

The next bounded monitoring boundary is an **opt-in synthetic claim**, not
production delivery. `backend/postgres/reconciliation_claim.py` atomically
claims qualifying adverse outcomes from the shared committed audit facts
once per outcome and fixed database-time window. It complements the
read-only rolling aggregate; it does not change the correction gateway,
command response, process-local monitor or audit sink.

```python
from postgres.reconciliation_claim import SyntheticReconciliationAlertClaims

claims = SyntheticReconciliationAlertClaims(
    pool.lease, threshold=3, window_seconds=60,
)
new_claims = claims.claim(deadline=deadline)
```

Migration `0005_reconciliation_alert_claim.sql` adds an append-only synthetic
claim table. Its unique key is `(outcome, window_seconds, window_start)`;
the threshold and database transaction timestamp are recorded as evidence of
the winning policy. The claim query uses PostgreSQL `transaction_timestamp()`
and an epoch-aligned, integer 1–3600-second tumbling window, counts only
committed in-window adverse facts, and inserts qualifying outcomes with
`ON CONFLICT DO NOTHING`. Concurrent workers can return only the claims they
actually inserted. Changing the threshold cannot re-claim an outcome in the
same window; a different configured window size has a distinct key. Results
are validated and deterministically ordered, with only a fixed event name,
outcome, saturated threshold count and configured window. No request ID, key,
tenant, station, actor, shift, amount, SQLSTATE or driver detail is selected
or emitted.

The same request deadline bounds acquisition and the transaction. A known
transaction abort follows the existing bounded retry policy; an ambiguous
commit remains unknown and is not replayed by this boundary. A committed
claim can therefore be unreported if the acknowledgement or downstream
consumer fails. It is **not** a delivery receipt, durable outbox, paging
decision, retention policy, access-control policy or production monitoring.
No scheduler, HTTP route, sink, automatic correction replay or production
connection is introduced.

Driver-independent contracts cover configuration and expiry before
acquisition, fixed SQL and bounded output, invalid results, one transaction
and unknown-commit behavior. Disposable PostgreSQL tests use two concurrent
synthetic workers to prove one claim per outcome/window, threshold and
matched/old/future exclusion, repeated observation, changed threshold,
distinct window configuration and append-only/database guards. Only synthetic
IDs and isolated schemas are used; production monitoring/routing, audit
retention/access controls, session/gateway configuration, accounting/security
review and UAT remain outstanding. No production connection, live data,
merge or deployment is part of this slice.


## Synthetic durable alert handoff and explicit receipt

The next bounded monitoring boundary is an **opt-in synthetic durable
handoff**, not production delivery. Migration `0006_reconciliation_alert_outbox.sql`
adds an append-only outbox keyed by the existing claim's
`(outcome, window_seconds, window_start)`. An AFTER INSERT trigger enqueues
the claim in the **same transaction**; the migration also backfills existing
claims. A rolled-back claim cannot leave an outbox entry, and a committed claim
cannot be lost merely because its acknowledgement or consumer failed.

`backend/postgres/reconciliation_outbox.py` exposes a trusted, deadline-bound
`pending()` read and an explicit `acknowledge()` command. A pending entry
contains only the fixed event name, adverse outcome, threshold count, integer
window and canonical UTC window start. The composite key is stable for
synthetic consumer idempotency. Reads are bounded to 1–100 entries and ordered
by window start, window size and outcome. Multiple consumers can observe the
same pending entry; **read is not a reservation**. Only after its own
synthetic sink confirms receipt should a consumer append the receipt.
Identical acknowledgements are no-ops; an unknown key or mismatched threshold
is rejected. The receipt is append-only and unique per outbox key.

```python
from postgres.reconciliation_outbox import SyntheticReconciliationAlertOutbox

outbox = SyntheticReconciliationAlertOutbox(pool.lease)
for entry in outbox.pending(deadline=deadline, limit=20):
    # A real consumer would first confirm its own idempotent sink.
    # This reference does not route, page, send or schedule anything.
    outbox.acknowledge(entry, deadline=deadline)
```

The example acknowledgement represents an explicitly confirmed **synthetic**
consumer action, not an external delivery guarantee. A crash before receipt
leaves the entry pending; a crash after sink confirmation but before receipt
can redeliver it. An ambiguous receipt commit is not replayed or interpreted
as delivery by this boundary. There is no automatic retry of a correction,
no gateway/HTTP route, no external sink, no scheduler, no retention/deletion
policy, no access-control or production monitoring claim. No request ID,
key, tenant, station, actor, shift, amount, SQLSTATE or driver detail is
selected or emitted. The same request deadline bounds acquisition and SQL.

Driver-independent contracts cover configuration, bounded reads, strict entry
and result validation, stable secret-safe output, idempotent receipts, unknown
keys, expiry before acquisition and ambiguous commits. Disposable PostgreSQL
tests prove atomic claim/outbox creation, rollback, repeated pending reads,
concurrent idempotent acknowledgement, receipt exclusion, foreign keys and
append-only guards. Only synthetic IDs and isolated schemas are used; production
routing, retention/access controls, session/gateway configuration,
accounting/security review and UAT remain outstanding. No live data,
production connection, merge or deployment is part of this slice.


## Synthetic idempotent alert delivery confirmation

The next bounded monitoring boundary after the durable outbox is a
**synthetic, database-backed idempotent sink** and an explicit one-shot
consumer. Migration `0007_reconciliation_alert_delivery.sql` adds an
append-only confirmation table keyed by the existing outbox composite key.
It references the outbox, stores only the fixed outcome/window key and a
database timestamp, and does not implement external routing, paging or
production delivery.

`SyntheticReconciliationAlertSink.deliver()` validates the exact canonical
outbox entry and threshold, then inserts a confirmation or verifies an
identical existing confirmation in a deadline-bound transaction. A new
confirmation returns `True`; an already confirmed entry returns `False`.
Unknown keys, mismatched thresholds, invalid results, deadline expiry and
ambiguous commits fail closed. An ambiguous commit is not replayed or treated
as confirmation.

`SyntheticReconciliationAlertConsumer.run_once()` reads at most 1–100 pending
entries, confirms each through the injected synthetic sink, then appends the
outbox receipt under the **same** deadline. It never acknowledges before a
confirmed sink result. Pending reads are not reservations: concurrent
consumers may deliver the same key, but both sink confirmation and receipt
are idempotent. A failure stops the batch; already completed entries remain
completed. A crash after confirmation but before receipt leaves the entry
pending, and a later explicit run can confirm the same key without creating a
second sink fact before acknowledging it.

```python
from postgres.reconciliation_delivery import (
    SyntheticReconciliationAlertConsumer, SyntheticReconciliationAlertSink,
)
from postgres.reconciliation_outbox import SyntheticReconciliationAlertOutbox

outbox = SyntheticReconciliationAlertOutbox(pool.lease)
sink = SyntheticReconciliationAlertSink(pool.lease)
consumer = SyntheticReconciliationAlertConsumer(outbox, sink)
summary = consumer.run_once(deadline=deadline, limit=20)
```

The summary contains only the fixed event name and bounded counts; no request
ID, key, tenant, station, actor, shift, amount, SQLSTATE or driver detail is
selected or emitted. This is not an external sink, scheduler, routing/paging
policy, guaranteed delivery, production monitoring, retention/deletion or
access-control policy. No correction command is replayed or changed. Production
routing, session/gateway configuration, audit retention/access controls,
accounting/security review and UAT remain open. Only synthetic IDs and
isolated schemas are used; no live data, production connection, merge or
deployment is part of this slice.

Driver-independent contracts cover exact-key validation, idempotent sink
confirmation, confirmation-before-receipt ordering, bounded batches, deadline
expiry, invalid sink results and unknown commits. Disposable PostgreSQL tests
prove concurrent consumers create one confirmation and one receipt, a failure
between confirmation and receipt safely redelivers the same key, completed
entries disappear from pending reads, and confirmation facts are append-only
and foreign-key guarded.


## Synthetic fixed-policy alert routing evidence

The next bounded monitoring workstream is an **opt-in synthetic routing
boundary**, not production paging or an external destination. Migration
`0008_reconciliation_alert_route.sql` adds an append-only route fact keyed
by the existing confirmed delivery/outbox key. Its foreign key requires a
committed synthetic delivery confirmation; its CHECK constraint enforces the
same fixed outcome-to-route policy as the reference code:

| Adverse outcome | Synthetic route |
| --- | --- |
| `conflict`, `non_fresh` | `security_review` |
| `not_observed`, `unavailable` | `operations_review` |

`SyntheticReconciliationAlertRouteSink` validates the canonical outbox entry,
asks the injected synthetic delivery sink to confirm it, and then records the
fixed route in a separate deadline-bound transaction. A new route returns
`True`; the same route/key/threshold returns `False`. Unknown keys,
mismatched thresholds, conflicting routes, invalid results, expiry and
ambiguous commits fail closed. The route is never caller-selected. The
one-shot consumer may use this sink in place of the confirmation-only sink;
it acknowledges the outbox only after the route fact is confirmed. A crash
after delivery but before route, or after route but before receipt, leaves
the entry pending for explicit idempotent re-observation.

```python
from postgres.reconciliation_delivery import (
    SyntheticReconciliationAlertConsumer, SyntheticReconciliationAlertSink,
)
from postgres.reconciliation_outbox import SyntheticReconciliationAlertOutbox
from postgres.reconciliation_route import SyntheticReconciliationAlertRouteSink

outbox = SyntheticReconciliationAlertOutbox(pool.lease)
delivery = SyntheticReconciliationAlertSink(pool.lease)
route_sink = SyntheticReconciliationAlertRouteSink(pool.lease, delivery)
summary = SyntheticReconciliationAlertConsumer(outbox, route_sink).run_once(
    deadline=deadline, limit=20,
)
```

The route fact stores only the fixed outcome, window key, allowlisted route
and database timestamp. No request ID, idempotency key, tenant, station,
actor, shift, amount, SQLSTATE, driver detail, address or caller-selected
destination is selected or emitted. Driver-independent tests cover policy,
exact-key validation, ordering, idempotency, conflict, expiry, invalid
results and unknown commits. Disposable PostgreSQL tests cover concurrent
route/receipt creation, replay, immutable facts, foreign keys and policy
checks. This is not external routing, paging, a scheduler, production
monitoring, retention/deletion or access-control policy. Only synthetic IDs
and isolated schemas are used; no production connection, live data, merge
or deployment is part of this slice. Production routing, session/gateway
configuration, audit retention/access controls, accounting/security review
and UAT remain outstanding.


## Explicit synthetic reconciliation orchestration

The next bounded monitoring boundary is an **explicit, synchronous
claim-and-consume pass**, not a scheduler or production monitoring service.
`backend/postgres/reconciliation_orchestration.py` composes the existing
cross-worker claim boundary with the durable outbox, fixed-policy route sink
and one-shot consumer. It does not run inside the correction gateway or change
a correction response.

```python
from postgres.reconciliation_claim import SyntheticReconciliationAlertClaims
from postgres.reconciliation_delivery import (
    SyntheticReconciliationAlertConsumer, SyntheticReconciliationAlertSink,
)
from postgres.reconciliation_orchestration import SyntheticReconciliationAlertRun
from postgres.reconciliation_outbox import SyntheticReconciliationAlertOutbox
from postgres.reconciliation_route import SyntheticReconciliationAlertRouteSink

claims = SyntheticReconciliationAlertClaims(pool.lease, threshold=3, window_seconds=60)
outbox = SyntheticReconciliationAlertOutbox(pool.lease)
delivery = SyntheticReconciliationAlertSink(pool.lease)
route = SyntheticReconciliationAlertRouteSink(pool.lease, delivery)
consumer = SyntheticReconciliationAlertConsumer(outbox, route)
summary = SyntheticReconciliationAlertRun(claims, consumer).run_once(
    deadline=deadline, limit=20,
)
```

The limit is validated before any claim side effect. The same request deadline
bounds the claim and consumer; an expired deadline, invalid claim result,
claim failure or ambiguous claim commit stops before consumption. A consumer
failure does not roll back committed claims or outbox entries. A later
**explicit** invocation runs the consumer even when it creates no new claims,
so it can recover older pending entries through the idempotent route and
receipt boundaries. A partial batch is not represented as success; completed
entries remain completed and unacknowledged entries remain pending.

The returned summary contains only the fixed event name and bounded counts:
new claims, observed entries, new confirmations and new receipts. It contains
no outcome/window keys, request IDs, idempotency keys, tenant, station, actor,
shift, amount, SQLSTATE or driver detail. It is not an external delivery
receipt, scheduler, paging policy, production monitoring, retention/deletion
or access-control policy. No automatic correction replay, HTTP route,
production connection, live data, merge or deployment is introduced.

Driver-independent contracts cover limit-before-side-effect validation, shared
deadline and ordering, bounded/secret-safe summaries, invalid results,
unknown commits, expiry between claim and consumption and recovery when no
new claim is created. The disposable PostgreSQL test proves a failed route
leaves committed claims pending, a later explicit run drains them exactly once,
and a repeated run is empty. Production session/gateway configuration,
retention/access controls, external routing/paging, accounting/security review
and UAT remain outstanding.


## Synthetic routed-alert review queue and explicit review marker

The next bounded monitoring workstream is an **opt-in synthetic review
boundary** after fixed-policy routing. It does not implement external paging,
a production operator workflow, identity, scheduling or access control.
Migration `0009_reconciliation_alert_review.sql` adds an append-only review
marker with a foreign key to the existing route fact. A review cannot precede
a committed route, and there is at most one marker per outcome/window key.

`backend/postgres/reconciliation_review.py` exposes a bounded, deadline-bound
`pending()` read of unreviewed route facts and an explicit `review()` command.
The read returns the canonical outbox key, threshold and fixed route; it does
not reserve work. The command validates the exact entry and fixed outcome-to-route
policy before acquiring a connection. An identical marker is a no-op; an unknown
key, mismatched threshold/route, invalid result, expiry or ambiguous commit
fails closed. The same deadline bounds acquisition and SQL. A later explicit
read can observe whether an ambiguous marker committed; it is never replayed
automatically or interpreted as external delivery.

```python
from postgres.reconciliation_review import SyntheticReconciliationAlertReview

review = SyntheticReconciliationAlertReview(pool.lease)
for entry in review.pending(deadline=deadline, limit=20):
    # A synthetic reviewer explicitly records the fixed route/key only.
    review.review(
        entry, deadline=deadline,
        reviewer_tenant="synthetic-tenant", reviewer_actor="reviewer",
    )
```

The review marker contains the fixed outcome/window key, database review
timestamp, and the verified reviewer tenant/actor supplied by the trusted
gateway. Migration 0010 leaves markers created before attribution explicitly
unattributed (both identity columns NULL); it does not invent or backfill an
actor. The pending queue never returns reviewer identity. No request ID,
idempotency key, station, shift, amount, SQLSTATE, driver detail, address or
caller-selected destination is selected or stored. It is not proof a person saw an alert, an external
receipt, a production retention/deletion policy, or a substitute for security
review. No correction response, HTTP route, background loop, production
connection, live data, merge or deployment is introduced.

Driver-independent contracts cover limit and exact-key validation, bounded
secret-safe results, idempotency, conflicting/unknown routes, deadline expiry
and ambiguous commits. Disposable PostgreSQL tests prove route-before-review,
concurrent idempotent markers, queue exclusion, foreign keys and append-only
guards. Production session/gateway configuration, external routing/paging,
retention/access controls, accounting/security review and UAT remain
outstanding; only synthetic IDs and isolated schemas are used.


## Synthetic authenticated global alert-review gateway

The next bounded Security / Backend workstream composes the existing routed
review queue with verified identity. The queue is **global**: its facts contain
no tenant or station, so a station supervisor is not implicitly entitled to
read or mark it. The opt-in gateway requires an explicitly configured
synthetic reviewer tenant **and** actor, plus the verified `supervisor` role.
The trusted configuration is not selected from request parameters or headers.
This is a synthetic global service-account policy, not a production operator
identity, station-scoped authorization model or external paging acknowledgement.

`backend/postgres/reconciliation_review_gateway.py` exposes only:

| Method | Path | Result |
| --- | --- | --- |
| GET | `/v1/reconciliation/alerts/review?limit=20` | 200 bounded pending queue |
| POST | `/v1/reconciliation/alerts/review` | 201 new marker; 200 exact replay |

GET accepts only an optional integer `limit` from 1–100 (default 20). POST
requires the exact canonical routed entry returned by GET as JSON; it accepts
no query, actor, tenant, station, caller-selected route or additional fields.
Authentication and the explicit global reviewer policy run before query/body
validation or connection acquisition. A missing/invalid verified identity is
401; any other verified actor, tenant or role is 403. Unknown or mismatched
entries fail closed; an ambiguous commit is not replayed or called success.
The same request deadline bounds the existing review transaction and lease.
The response contains only fixed event names, bounded queue entries or a
boolean marker result. Telemetry classifies the route without raw path, claims,
tokens, query, body, keys or driver details.

```python
from postgres.reconciliation_review_gateway import application

app = application(
    pool.lease, verifier, issuer, audience, synthetic_event_sink,
    reviewer_tenant="synthetic-tenant", reviewer_actor="reviewer",
)
```

Driver-independent contracts cover verified reviewer authorization before
validation/acquisition, bounded query and canonical body validation,
idempotency, ambiguous commits and secret-safe telemetry. Disposable
PostgreSQL coverage proves a routed synthetic claim is visible only to the
configured reviewer, is marked once and disappears from the pending queue.
New markers persist the verified reviewer tenant and actor in the same
append-only row as the review fact; exact replay by that reviewer is a no-op,
and a different identity cannot overwrite the first attribution. Legacy
markers remain explicitly unattributed. This improves audit provenance but
does not prove that a person saw an alert or that an external system received
it. Production session/gateway configuration, external routing/paging,
retention/deletion and access-control review, accounting and security review,
browser/device UAT and deployment remain outstanding.
Only synthetic claims, IDs and disposable schemas are used; no production
connection, live data, merge or deployment is part of this slice.


## Synthetic connection-pool capacity snapshot

The PostgreSQL reference pool exposes SyntheticConnectionPool.metrics_snapshot() as a process-local, read-only diagnostic. It reports only current capacity gauges (total, idle, leased, creating, waiting, closed) and monotonic counters for successful acquisitions, newly created/reused connections, waits, capacity timeouts, factory failures, discarded connections and idle connections closed during shutdown.

The snapshot contains no connection objects, DSNs, request identifiers, tenant/actor values, exception text or credentials. Each call returns a fresh mapping; callers may serialize it in local synthetic tests without mutating pool state. It is intentionally not an HTTP route, telemetry sink, durable metric, alert, external delivery mechanism or production monitoring integration. A production service must separately choose an authenticated metrics endpoint/exporter, aggregation interval, cardinality policy, alert thresholds and retention/access controls after security review.

Driver-independent tests verify creation/reuse/release/shutdown gauges, capacity wait/timeout counters, unhealthy connection discard and snapshot copy isolation. Only in-memory fake connections are used.


## Provider-neutral outbound alert transport contract (synthetic only)

The remaining external-routing gap now has a provider-neutral adapter boundary
in `backend/postgres/reconciliation_transport.py`. It composes after the
existing fixed-policy route sink and before the existing outbox receipt. It
does **not** configure an HTTP client, webhook URL, paging vendor, credentials,
scheduler or production destination.

The adapter requires an exact mapping for the two fixed route classes:
`security_review` and `operations_review`. Values are opaque destination
handles, not URLs or caller-provided addresses. The route is derived only
from the canonical outcome policy; an entry cannot select its own destination.
Before invoking the injected transport, the adapter confirms the durable
route fact. It sends only the fixed event name, adverse outcome, count,
window size and canonical UTC window start.

Each delivery attempt receives a stable SHA-256 idempotency key derived from
the canonical route/outcome/window claim, plus a timeout no greater than the
remaining request deadline or the configured two-second default (maximum ten
seconds). The provider callable must enforce that timeout and deduplicate the
key. It must return exactly `accepted` for a new acceptance or `duplicate`
for an already accepted key. Exceptions and all other responses fail closed
with a bounded error; provider response bodies and exception text are not
forwarded. A successful duplicate is still sufficient for the consumer to
append the outbox receipt.

The adapter is synchronous and cannot forcibly interrupt an injected callable
that ignores its timeout. If a provider accepts an alert but the local deadline
expires before receipt acknowledgement, the entry remains pending and a later
explicit run retries with the same idempotency key. This is **at-least-once
attempt delivery with provider-side deduplication**, not an exactly-once or
human-page guarantee. A production provider, endpoint allowlist, secret
management, TLS policy, provider-specific acknowledgement semantics, retry
budget, alert thresholds, monitoring, retention/access controls and security
approval must be configured separately.

Driver-independent tests use only synthetic route facts and an in-memory fake
transport. They cover fixed destination selection, payload minimization,
opaque destination validation, route-before-send ordering, generic provider
failure, no receipt on unconfirmed delivery, deadline handling and stable
idempotency across a post-send timeout. No network, live endpoint, production
credential, real alert or station data is used. No scheduler, merge or
deployment is introduced.

## Bounded provider retry budget (synthetic only)

The provider-neutral transport now supports a bounded synchronous retry
policy without configuring a real provider. A trusted provider adapter may
raise RetryableAlertTransportError only when it has positively classified
a transient condition such as a temporary service failure or rate limit.
Unknown exceptions, malformed responses and ordinary failures are not
retried.

The default policy allows at most three total attempts with 50 ms then 100 ms
exponential backoff and a 500 ms maximum delay. Configuration is bounded to
1–5 attempts, a positive backoff base no greater than one second, and a
maximum retry delay no greater than two seconds. A provider retry-after
value is honoured when it fits the configured maximum; if it exceeds the
maximum, the adapter fails closed rather than retrying before the provider's
requested time. The same destination, minimal payload and stable idempotency
key are reused for every attempt. Each attempt receives a timeout bounded by
the remaining request deadline, and no sleep begins unless the complete delay
fits that deadline.

Exhaustion returns the existing generic alert_transport_unavailable error.
The consumer does not append a receipt, so the durable outbox entry remains
pending for a later explicit invocation. If the provider accepted an earlier
attempt but its acknowledgement was lost, the repeated key lets the provider
return duplicate safely. This is a bounded attempt budget, not a scheduler,
durable attempt counter, automatic retry queue, dead-letter policy or
exactly-once delivery guarantee. Provider-specific classification and
idempotency still require a reviewed adapter.

Driver-independent tests use a fake clock, fake sleeper and in-memory
transport only. They cover transient retries, same-key duplicate recovery,
retry exhaustion, rate-limit compliance, deadline suppression and invalid
retry configuration. No network, provider credential, real alert or station
data is used.



## Durable synthetic alert retries and dead-letter recovery

Migration `0012_reconciliation_alert_retry.sql` adds mutable retry state alongside
the existing append-only outbox, receipt and delivery facts. Every outbox row
receives one retry-state row, including a backfill for existing synthetic
entries. New outbox inserts seed retry state transactionally.

When the consumer is paired with `ReconciliationAlertTransport` and a
PostgreSQL outbox, it claims due work with `FOR UPDATE SKIP LOCKED` and a
random 30-second lease. Other sinks retain the existing one-shot contract.
Concurrent workers skip leased entries. A claim increments a durable attempt
count; an expired final lease is moved to the dead-letter history on the next
explicit worker invocation. A receipt and retry-state completion are committed
in one transaction. The retry queue can also be injected explicitly for a
reviewed provider boundary.

Classified transient failures (`alert_transport_unavailable`,
`request_deadline_exceeded` and `commit_outcome_unknown`) use deterministic
5/10/20/40-second backoff between durable worker leases, capped at five leases
per generation. The provider adapter retains its separate bounded in-call
retry budget. Unclassified provider failures, malformed acknowledgements and Retry-After values beyond the
provider adapter's safe in-call cap are dead-lettered immediately with the
`alert_rate_limited` code; the durable queue never retries those rate-limited
items early. Raw exception text and
provider response bodies are never stored. A failed durable
failure update leaves the lease to expire and be reclaimed safely.

Dead-letter history is append-only. Requeue is an explicit operation that
requires an injected trusted authorization callback and one of three fixed
reason codes. The callback must validate the supplied reviewer against the
trusted identity boundary and return exactly a normalized
`{"tenant": "...", "actor": "..."}` mapping; a boolean allow result is not
sufficient. The queue validates both identifiers and stores them with the
reason code, generation and database timestamp in the append-only requeue
event. Migration `0013_reconciliation_alert_requeue_attribution.sql` adds
paired reviewer columns and a database insert guard. Existing synthetic
requeue rows remain explicitly unattributed (both columns NULL); new inserts
cannot omit either identifier. Raw reviewer objects, tokens, claims and
request data are never stored. The next worker run can then claim the replayed
item. A production implementation must bind the callback to its reviewed
reviewer authorization, identity mapping and audit policy.

This remains an explicitly invoked worker boundary: no background scheduler,
real provider, external endpoint, production credential, station data or
automatic production alert is configured. Tests use only synthetic audit
claims and disposable PostgreSQL schemas. Lease expiry and retries provide
at-least-once attempts; provider idempotency remains required for safe external
delivery. No exactly-once or human-page guarantee is claimed.


## Verified synthetic dead-letter inspection and requeue gateway

`backend/postgres/reconciliation_retry_gateway.py` exposes an opt-in WSGI
boundary around the durable retry queue:

| Method | Path | Behavior |
| --- | --- | --- |
| GET | `/v1/reconciliation/alerts/dead-letters?limit=20` | Read at most 100 unresolved dead-letter entries |
| POST | `/v1/reconciliation/alerts/dead-letters/requeue` | Requeue one canonical entry into the next generation |

Both routes require a cryptographically verified supervisor principal whose
tenant and actor exactly match the explicitly configured global synthetic
reviewer. A supervisor role alone is insufficient because the underlying
dead-letter queue is global rather than station-scoped. The configured
reviewer is not selected from query parameters, request JSON, identity
headers or a caller-supplied principal.

The requeue body contains exactly `entry`, `generation` and `reason_code`.
It cannot include reviewer identity, tenant, station, route or destination.
The gateway passes the exact `Principal` instance created by verified
identity middleware to the queue's authorization callback; only that
callback returns the normalized reviewer tenant/actor pair persisted by
migration `0013_reconciliation_alert_requeue_attribution.sql`. The
append-only requeue event stores those two verified identifiers, the fixed
reason code, next generation and database timestamp. A stale generation
returns a conflict and is not requeued.

Dead-letter timestamps are serialized as canonical UTC strings. The response
contains only the canonical synthetic alert fact, generation, attempt count,
fixed failure code and timestamp; it never returns reviewer identity,
credentials, provider response data or exception text. Request telemetry
classifies both paths with one fixed route label and retains no caller path
segments, headers or body.

Driver-independent tests cover authentication before body parsing or lease
acquisition, exact global reviewer authorization, spoofed identity rejection,
bounded pagination, strict payload and reason validation, stale requeue,
ambiguous commit handling and safe telemetry. The PostgreSQL integration test
uses a disposable schema to create a synthetic dead letter, requeue it through
the verified gateway, assert reviewer attribution, and prove the next worker
generation can claim it.

This is a synthetic gateway composition, not a production identity provider,
operator console, durable audit viewer, scheduler or provider integration.
Production still requires a reviewed global-reviewer policy, native OIDC
configuration, operational session management, access/retention policy,
security and accounting approval, and UAT. No production identity, network,
provider, live station data, merge or deployment is used.


## Restricted synthetic alert audit history

The new backend PostgreSQL history adapter combines the append-only
dead-letter and requeue tables into one read-only history stream. The opt-in
gateway exposes:

| Method | Path | Behavior |
| --- | --- | --- |
| GET | /v1/reconciliation/alerts/dead-letters/history?limit=20 | Read a bounded newest-first audit page |
| GET | /v1/reconciliation/alerts/dead-letters/history?limit=20&cursor=... | Continue after the last event in the previous page |

The history route uses the same exact configured global supervisor principal
as dead-letter inspection and requeue. It authenticates before parsing query
parameters or acquiring a database lease. Pages contain at most 100 events
and use a URL-safe opaque keyset cursor over UTC timestamp, event type and
event ID; the cursor is pagination state, not an authorization credential.
Ordering is newest-first with deterministic tie-breakers. Repeat the first
page to see events created after a prior page was read; pagination is not a
long-lived database snapshot.

Each event includes the canonical synthetic alert fact, generation and
timestamp. Dead-letter events include the bounded attempt count and fixed
failure code. Requeue events include the fixed reason code and only the
verified reviewer tenant/actor pair persisted by migration 0013. Legacy
requeue rows with both reviewer fields NULL remain explicitly unattributed;
a partial reviewer pair or malformed stored row fails closed. Provider
responses, exception text, credentials, tokens and request bodies are never
returned. Request telemetry classifies the route with the existing fixed
reconciliation.alert_dead_letter label.

Driver-independent tests cover keyset ordering, cursor round trips and
rejection, authorization before lease acquisition, bounded query validation,
legacy unattributed rows and safe response shape. A disposable PostgreSQL
integration test creates a synthetic dead letter, requeues it through the
verified gateway, then reads both immutable events across two pages and
checks reviewer attribution.

This is a restricted read-only reference interface, not a production audit
retention/export service. Production still requires a reviewed identity
provider, operator authorization policy, retention/deletion and access
controls, monitoring, security/accounting approval and UAT. Only synthetic
facts and disposable PostgreSQL schemas are used; no production credentials,
live data, merge or deployment is part of this workstream.
