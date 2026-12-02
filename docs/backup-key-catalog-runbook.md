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
