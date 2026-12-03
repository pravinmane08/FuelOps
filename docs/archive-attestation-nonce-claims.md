# Durable archive-attestation nonce claims (synthetic reference)

`PostgresArchiveNonceClaims` provides an atomic, cross-process single-use nonce claim for signed archive-absence attestations.

## Contract

- Migration `0019_archive_attestation_nonces.sql` creates a table keyed by the SHA-256 digest of the nonce. Raw nonces are not persisted.
- A claim removes expired rows using PostgreSQL `clock_timestamp()` and inserts with `ON CONFLICT DO NOTHING`. The unique primary key is the concurrency/replay barrier across workers and restarts.
- The injected connection factory owns connection configuration. The adapter commits successful claims, rolls back errors, and closes the acquired connection.
- The attestor accepts an optional `nonce_claim(nonce, expires_at=...)` callback. When configured, a failed claim or database error fails closed. The process-local set remains only as a test/reference fallback.
- Nonce rows are retained until their attestation expiry; cleanup occurs during subsequent claims. Operational cleanup/monitoring and database privilege policy require separate review.

This is a schema and adapter contract tested with synthetic fixtures. It does not configure a production database, credentials, connection pool or migration rollout. Production adoption requires reviewed migration ordering, least-privilege table access, availability policy and PostgreSQL integration tests against the intended deployment topology.


## Review hardening

- The nonce insert is conditional on `expires_at > clock_timestamp()`, using PostgreSQL time as the authority. This prevents a caller clock that lags the database from deleting an expired claim and immediately recreating it.
- Archive staging uses one mutable `bytearray` buffer rather than retaining a list of chunks and allocating a second full-size joined payload. The reserved artifact budget therefore covers the sole in-flight payload buffer; the public retrieval result may still allocate a caller-owned copy.
- Synthetic regression tests cover already-expired claims and the single-buffer staging contract.

These changes address the two P2 review findings on PR #16. They do not replace real PostgreSQL concurrency tests or a production storage adapter.
