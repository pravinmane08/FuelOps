# PostgreSQL ledger migration and concurrency v1 — synthetic reference

This is a focused PostgreSQL reference slice for the [stock](stock-api-v1.md)
and [shift lifecycle](shift-close-api-v1.md) workstreams. It does **not**
replace the SQLite WSGI store, integrate a production database, configure
credentials, or claim production readiness.

## Migration contract

`backend/postgres/migrations/0001_ledger.sql` creates scoped station,
movement, shift-open, shift-close and approval facts. The migration runner records the SHA-256 checksum of each ordered SQL file in
\`fuelops_schema_migration\`, applies pending migrations transactionally, and
rejects a changed applied migration. The caller must select an isolated
schema and pass its exact name as \`expected_schema\`; the test harness creates
and drops a unique schema for each test.

\`plan_migrations(connection, expected_schema=...)\` is a read-only preflight:
it issues only SELECT statements and never opens, commits, or changes the
connection. It returns \`pending\`, \`current\`, or \`blocked\`, together with
applied/pending filenames and fixed blocker codes. It blocks on a schema
mismatch, malformed or duplicate migration versions, missing applied files,
checksum drift, and an earlier pending migration followed by a later applied
migration. Numeric version gaps are allowed because version numbers may be
reserved; applied files must still form an ordered prefix.

\`apply_migrations\` requires \`expected_schema\`, runs the same preflight before
creating migration metadata, then rechecks under the exclusive migration
history lock before executing any SQL file. All pending files remain in one
transaction. A blocked preflight performs no migration DDL.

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
correctness over throughput. Production adoption still requires a reviewed
transaction/retry policy (including deadlocks and serialization failures),
least-privilege roles, a trusted fixed search_path, monitoring, load testing,
and an approved deployment runbook. Do not expose these tables directly to
clients or treat database constraints as authentication.

## Rollout and rollback policy

Run the read-only preflight against the intended isolated schema before any
rollout. Stop on \`blocked\`; review every pending filename and checksum before
proceeding. The apply path repeats the check under its migration lock, so a
stale preflight cannot authorize changed files or silently skip older work.

There are deliberately no automatic down migrations. Before commit, a failed
migration transaction rolls back as a unit. After a migration commits, use a
reviewed forward-only corrective migration for schema changes; never rewrite
or delete append-only business facts to simulate rollback. Restoring a
verified backup is an incident-recovery action requiring a separately
reviewed procedure. This reference does not perform production rollout,
backup, restore, or deployment.

## Synthetic backup and restore drill (CI only)

The PostgreSQL CI job now runs `backend/postgres/backup_restore_drill.py`
after the migration/concurrency suite. It requires the explicit
`FUELOPS_BACKUP_RESTORE_DRILL=1` opt-in and accepts only the documented
loopback test DSN `postgresql://fuelops_test:...@localhost:5432/fuelops_test`.
Remote hosts, other database/user names, nonstandard ports and DSN query
options are rejected before a connection is opened.

The drill applies every checksum-pinned migration to a fresh synthetic schema,
seeds synthetic shift, movement, correction, approval and certificate-inventory
facts, then creates a temporary custom-format archive with PostgreSQL 16
`pg_dump`. It restores that archive into a separately created temporary
PostgreSQL 16 database and verifies:

- migration history is current and every stored checksum matches;
- every restored base-table row matches the source snapshot;
- indexes, constraints, trigger definitions and function definitions match;
- the append-only movement trigger still rejects updates; and
- an identity sequence continues above the restored maximum ID.

The dump file is held in a temporary directory and removed after the drill.
The source schema and restore database are dropped in cleanup. The command
prints only aggregate counts and pass/fail markers; subprocess diagnostics,
DSNs and passwords are never emitted. The unit tests exercise the local-DSN
guard and explicit opt-in without requiring PostgreSQL.

This validates the repository's synthetic schema backup/restore path only.
It is not a production backup schedule, off-site retention policy, encryption
key-management plan, point-in-time recovery guarantee or incident-recovery
approval. Production backup retention, access controls, restore objectives,
cross-region copies and recurring restore rehearsals still require separate
review and UAT.

## Synthetic point-in-time recovery drill (CI only)

The PostgreSQL CI job also runs backend/postgres/pitr_drill.py with the
explicit FUELOPS_PITR_DRILL=1 opt-in. It requires Docker and the already
available postgres:16 image; the drill uses --pull=never, so it does not
fetch an image or contact a registry. Two temporary PostgreSQL containers
bind only to loopback ports 55432 and 55433. Their data directories, WAL
archive and physical base backup live under one temporary directory.

The drill takes a physical base backup before creating a synthetic probe
table, inserts one marker, creates a named restore point, then inserts a
second marker. It records the WAL segment containing the post-target commit,
forces WAL archival, and waits until that exact segment exists as a non-empty
file in the temporary archive. It restores the base backup with the archived WAL, stops
just before the named restore-point record, promotes the recovered instance,
and verifies that the pre-target marker exists while the post-target marker
does not. Containers and temporary files are removed in a finally cleanup
path; a short-lived root helper restores host ownership of temporary files.
Output contains aggregate verification facts only; Docker diagnostics,
passwords and filesystem paths are not printed.

This is a deterministic CI test of PostgreSQL 16 named-restore-point replay.
It is not continuous WAL coverage, a production RPO/RTO claim, off-site or
cross-region recovery, backup encryption/key recovery, storage-provider
retrieval, automated backup scheduling, or an approved incident runbook.
Those production controls still require separate design, access review,
retention policy, recurring rehearsals and UAT. The drill uses only synthetic
database markers and a per-run synthetic password; it does not read the
repository's normal PostgreSQL test DSN.

## Synthetic backup retention and recovery-objective planner (plan-only)

`backend/postgres/backup_policy.py` evaluates metadata-only backup manifests
without opening storage, reading archive bytes, contacting a KMS, or deleting
anything. `plan_backup_retention()` requires a caller-supplied UTC clock and
strict manifest fields: opaque backup ID, creation/recovery timestamps,
SHA-256 text, size, region, failure domain, encryption attestation, opaque
key reference, WAL-contiguity attestation, and an optional paired restore-test
timestamp/duration.

The default policy is explicit and bounded:

- retain the newest artifact per UTC hour for 24 hours;
- retain the newest artifact per UTC day for 7 days;
- retain the newest artifact per week for 4 weeks;
- retain the newest artifact per calendar month for 12 months;
- require at least two recoverable copies in distinct failure domains and
  one recoverable copy in each configured region;
- require a recoverable point no older than the configured RPO (one hour by
  default), and a recent successful restore measurement within the configured
  RTO (four hours by default); and
- require a restore verification no older than 30 days by default.

The planner returns fixed issue codes, aggregate RPO/RTO ages, retained opaque
backup IDs and advisory expiry candidates. If any readiness issue exists,
expiry candidates are suppressed. `deletion_performed` is always false; the
result is a review aid, not a deletion command or scheduler.

Important boundary: the planner validates the SHA-256 field's syntax but
does not hash artifact bytes. `encrypted` and `key_ref` are metadata
attestations from a future trusted storage adapter, not proof of encryption or
key recoverability. It does not implement cloud storage, cross-region copy,
KMS access, backup scheduling, artifact retrieval, deletion or legal hold.
Production adoption still requires a separately reviewed storage adapter,
least-privilege access policy, encryption/key recovery, retention/legal-hold
rules, RPO/RTO approval, recurring restore rehearsals and operational UAT.

Thirteen synthetic unit tests cover manifest validation, duplicate IDs,
RPO/RTO breaches, stale restore tests, region/failure-domain coverage,
retention buckets, blocked-plan expiry suppression and deterministic output.
No artifact bytes, production storage, credentials, KMS or live station data
are used.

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


## Synthetic signed backup manifest and archive-byte verification

The provider-neutral module backend/postgres/backup_integrity.py closes the
archive-integrity gap left by the metadata-only retention planner. It consumes
an already-open binary stream and does not open storage or contact a provider.

- create_signed_backup_manifest() hashes the actual archive bytes with
  SHA-256 in fixed 1 MiB chunks and records both the digest and exact byte
  count. Empty streams and caller-configured size-limit overruns are rejected.
- The manifest uses the same strict metadata fields as backup_policy.py,
  including the opaque backup ID, UTC creation/recovery timestamps, region,
  failure domain, encryption/key-reference attestations, WAL-contiguity
  attestation and optional paired restore-test facts.
- The envelope is versioned and uses Ed25519. The detached signature covers
  the canonical manifest, algorithm, version and opaque signing-key ID.
  Private-key material is never serialized into the envelope or returned.
- verify_signed_backup_manifest() requires a caller-supplied trusted public-key
  mapping, verifies the signature, then independently streams the supplied
  artifact and compares its actual SHA-256 digest and byte count with the
  signed manifest. It returns the manifest only after both checks pass.
- The input stream is consumed from its current position but is not closed.
  The default artifact limit is bounded to the signed 64-bit size range; the
  caller may choose a lower limit. Fixed error codes omit paths, bytes, key
  material and parser diagnostics.
- Thirteen synthetic unit tests use in-memory archive bytes and ephemeral
  Ed25519 keys. They cover valid signing, byte tampering, manifest/signature
  tampering, unknown keys, strict fields, empty/non-binary streams, size
  limits and stream ownership.

This is a cryptographic integrity primitive, not a storage integration.
Signing and verification keys remain caller-owned; no private key is persisted,
no KMS or trust-discovery service is contacted, and no key rotation, archive
encryption, upload/download, legal hold, retention deletion or backup schedule
is implemented. The existing encrypted and key_ref fields remain attestations
from a separately trusted storage adapter, not proof of KMS operation.
Only synthetic bytes and ephemeral test keys are used.


## Synthetic Ed25519 backup-signing key rotation (in-memory contract)

\`backend/postgres/backup_keyring.py\` adds a bounded provider-neutral rotation
contract on top of the signed-manifest functions:

- \`SyntheticBackupSigningKeyring\` accepts a caller-supplied Ed25519 private
  key and opaque signing-key ID. It does not generate, serialize, persist,
  fetch or export key material.
- \`sign()\` always uses the current active key. \`rotate()\` atomically changes
  the active signer to a caller-supplied replacement and drops the previous
  private-key reference held by the keyring.
- Previous public keys remain trusted for verification, so manifests signed
  before a rotation remain verifiable while newly signed manifests use the
  replacement key. Duplicate IDs, reused public-key material, invalid key
  types and conflicting active-key entries are rejected.
- The verification trust set is bounded to eight keys by default and sixteen
  at maximum. A full set blocks rotation; no historical key is silently
  evicted. Snapshot output contains only opaque key IDs and counts.
- Signing is serialized with rotation. Verification uses a snapshot of the
  trusted public-key set. The keyring never returns key objects or raw key
  bytes.

This is an in-memory lifecycle contract, not durable key custody. It does not
provide KMS/HSM integration, hardware-backed generation, secure storage,
key revocation, automatic retirement, archive encryption or a manifest
inventory. Historical public keys must remain trusted until an external,
complete archive inventory review establishes that no retained manifest
requires them. Only then may a caller construct a replacement keyring with
the retired keys omitted. Python object replacement is not a guaranteed
memory-zeroization mechanism; callers remain responsible for private-key
custody and process isolation.

Seventeen synthetic tests use ephemeral Ed25519 keys and in-memory archive
bytes. They cover initial signing, single and repeated rotations, historical
verification, duplicate/reused keys, bounded capacity, invalid trust stores,
unknown keys and secret-free snapshots. No production key, KMS, archive,
storage provider or live data is used.
