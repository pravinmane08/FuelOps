# Durable archive-attestation nonce claims (synthetic reference)

`PostgresArchiveNonceClaims` provides an atomic, cross-process single-use nonce claim for signed archive-absence attestations.

## Contract

- Migration `0019_archive_attestation_nonces.sql` creates a table keyed by the SHA-256 digest of the nonce. Raw nonces are not persisted.
- A claim removes expired rows using PostgreSQL `clock_timestamp()` and inserts with `ON CONFLICT DO NOTHING`. The unique primary key is the concurrency/replay barrier across workers and restarts.
- The injected connection factory owns connection configuration. The adapter commits successful claims, rolls back errors, and closes the acquired connection.
- The attestor accepts an optional `nonce_claim(nonce, expires_at=...)` callback. When configured, a failed claim or database error fails closed. The process-local set remains only as a test/reference fallback.
- Nonce rows are retained until their attestation expiry; cleanup occurs during subsequent claims. Operational cleanup/monitoring and database privilege policy require separate review.

This is a schema and adapter contract tested with synthetic fixtures. It does not configure a production database, credentials, connection pool or migration rollout. Production adoption requires reviewed migration ordering, least-privilege table access, availability policy and PostgreSQL integration tests against the intended deployment topology.
