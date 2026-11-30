"""Apply checksum-pinned PostgreSQL reference migrations to the current schema."""
from hashlib import sha256
from pathlib import Path

from .migration_plan import MIGRATIONS, plan_migrations


def apply_migrations(connection, *, expected_schema, migration_dir=MIGRATIONS):
    """Apply pending migrations atomically after a fail-closed preflight.

    The caller selects an isolated schema via search_path. No production
    connection or credentials are supplied by this module. The same plan is
    checked again under the migration-history lock before any SQL file runs.
    """
    migration_dir = Path(migration_dir)
    with connection.transaction():
        initial = plan_migrations(
            connection, expected_schema=expected_schema, migration_dir=migration_dir
        )
        if initial["blockers"]:
            raise ValueError("migration_preflight_blocked: " + ", ".join(initial["blockers"]))

        connection.execute("""
            CREATE TABLE IF NOT EXISTS fuelops_schema_migration (
                version text PRIMARY KEY,
                checksum text NOT NULL
            )
        """)
        connection.execute("LOCK TABLE fuelops_schema_migration IN EXCLUSIVE MODE")
        plan = plan_migrations(
            connection, expected_schema=expected_schema, migration_dir=migration_dir
        )
        if plan["blockers"]:
            raise ValueError("migration_preflight_blocked: " + ", ".join(plan["blockers"]))

        for name in plan["pending"]:
            body = (migration_dir / name).read_bytes()
            checksum = sha256(body).hexdigest()
            if checksum != plan["checksums"][name]:
                raise ValueError("migration_files_changed_during_preflight: " + name)
            # No parameters: psycopg uses the simple protocol for the SQL file.
            connection.execute(body.decode("utf-8"), prepare=False)
            connection.execute(
                "INSERT INTO fuelops_schema_migration (version, checksum) VALUES (%s, %s)",
                (name, checksum),
            )
