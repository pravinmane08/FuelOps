# Synthetic backup signing-key catalog runbook

This runbook covers the PostgreSQL-backed public-key catalog introduced by
migration 0018. It is a reference contract for synthetic CI and local
disposable databases, not a production key-custody procedure.

## Run the contract tests

Use a disposable PostgreSQL 16 database with a dedicated test role. Never
point these tests at a production database.

\`\`\`sh
export FUELOPS_POSTGRES_DSN='postgresql://fuelops_test:...@127.0.0.1:5432/fuelops_test'
export PYTHONPATH=backend
python -m unittest postgres.test_backup_key_catalog -v
\`\`\`

The test fixture creates a uniquely named schema, applies checksum-pinned
migrations, uses ephemeral Ed25519 keys and in-memory synthetic archive bytes,
then drops the schema. The no-DSN backend job runs the driver-independent
validation test and skips PostgreSQL integration tests.

## Key lifecycle

1. Register a public key as \`staged\`. The private key remains with the caller.
2. Activate it explicitly. PostgreSQL demotes the previous signer to
   \`verify_only\` and activates the selected key in one transaction.
3. Load the keyring using the caller-supplied active private key. The catalog
   verifies that its public key matches the active catalog entry.
4. Verify archive bytes and record each signed manifest reference with its
   key ID, canonical manifest digest, artifact digest and retention timestamp.
5. Keep historical keys \`verify_only\` while any manifest reference remains.
6. Release a reference only after a trusted archive-inventory component
   attests \`archive_absent\`. The reference row is retained and an immutable
   release event is appended.
7. Retire a verify-only key only when no unreleased references remain.

Emergency compromise revocation requires a separate caller authorization.
It immediately removes the key from the verification trust set and does not
release or delete any manifest references. If the active key is compromised,
the catalog deliberately leaves no active signer; a replacement must be
registered and activated explicitly.

## Security boundaries

- PostgreSQL stores public key bytes, fingerprints, opaque backup IDs,
  digests, retention metadata and append-only lifecycle events only.
- Private keys, KMS/HSM handles, passphrases and provider credentials are not
  stored or returned by this module.
- The archive-absence authorizer is an injected trust boundary. CI uses a fake
  authorizer; production use requires a separately reviewed archive inventory
  and authorization implementation.
- This catalog does not upload, download, encrypt, delete or archive backups.
  It does not configure KMS/HSM, legal holds, backup scheduling or deployment.
- Do not revoke a verify-only key merely because its retention timestamp has
  elapsed. First establish that the archive is actually absent and that no
  legal or operational hold remains.

 
## Synthetic archive-store adapter

`postgres.backup_archive_store.SyntheticBackupArchiveStore` exercises the
archive put/retrieve boundary against the signing-key catalog. It is an
in-memory contract only; it is not a durable storage provider.

- `put_archive` reads a caller-owned binary stream with a 32 MiB default
  limit (64 MiB maximum per object, 64 MiB default aggregate and 256 MiB
  aggregate maximum), then asks the catalog to verify the signed envelope
  against the actual bytes and persist the manifest/key reference before the
  object becomes visible.
- Backup IDs are immutable. An exact replay is idempotent; a different
  envelope or archive for an existing ID is rejected.
- The default object count is 128. Capacity is checked before a catalog
  reference is created. A single staging slot reserves the maximum per-object
  footprint before reading a stream; stored plus in-flight bytes therefore
  remain within the aggregate memory budget. Concurrent staging is rejected
  rather than allowed to exceed the bound.
- `get_archive` loads the catalog's current active and verify-only public
  keys, verifies the Ed25519 signature, re-hashes the stored bytes and checks
  the requested backup ID before returning the archive.
- Revoked or otherwise untrusted signing keys fail retrieval closed. Historical
  archives remain verifiable after normal key rotation while their key stays
  in the catalog trust set.
- The inventory snapshot exposes only backup ID, key ID, SHA-256 and byte
  count. It does not return archive bytes or detached signatures.

The adapter has no filesystem, network, cloud SDK, encryption, delete or
retention-enforcement operation. It does not attest archive absence and
cannot release a catalog reference. Those actions remain behind a separately
reviewed storage inventory and authorization boundary.

Run the driver-independent contracts:

    PYTHONPATH=backend python -m unittest postgres.test_backup_archive_store -v

The same test module includes a PostgreSQL 16 integration test that stores
and retrieves a synthetic archive across signing-key rotation when
`FUELOPS_POSTGRES_DSN` points to a disposable database. No production
archives, credentials or storage endpoints are used.


## Signed synthetic archive-absence attestation

`postgres.backup_absence_attestation.SyntheticArchiveAbsenceAttestor` is a
provider-neutral, synthetic authorization adapter for the catalog's injected
`authorize_release` callback. A separately trusted inventory supplies a
signed Ed25519 statement binding the exact backup ID, catalog key ID, manifest
digest and artifact digest, with `result=archive_absent`, an observation time
and a one-use nonce. The verifier checks the signer against an explicitly
configured public-key map, rejects stale/future statements, mismatched
references, unknown signers and replayed nonces, and returns only the exact
`{authorized, reason_code}` decision expected by the catalog.

This verifier does not inspect storage and cannot prove absence by itself. Its
inventory provider and signing key are a trust boundary. Nonce replay tracking
is process-local; production use requires durable replay protection, protected
key custody, independent inventory controls and a separately reviewed legal /
operational hold check. The synthetic contract tests use ephemeral keys and
synthetic metadata only:

    PYTHONPATH=backend python -m unittest postgres.test_backup_absence_attestation -v

Signature parsing is strict: the verifier accepts only the canonical 86-character
unpadded base64url encoding of a 64-byte Ed25519 signature. Invalid alphabet,
non-canonical encodings and alternate padding forms fail closed before
cryptographic verification. This avoids permissive decoder behavior where
ignored characters could create multiple textual representations of the same
signature.
