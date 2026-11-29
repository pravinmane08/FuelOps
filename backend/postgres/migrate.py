"""Apply checksum-pinned PostgreSQL reference migrations to the current schema."""
from hashlib import sha256
from pathlib import Path

MIGRATIONS = Path(__file__).with_name("migrations")


def apply_migrations(connection):
    """Apply pending migrations atomically; reject edited applied migrations.

    The caller selects an isolated schema via search_path. No production
    connection or credentials are supplied by this module.
    """
    with connection.transaction():
        connection.execute("""
            CREATE TABLE IF NOT EXISTS fuelops_schema_migration (
                version text PRIMARY KEY,
                checksum text NOT NULL
            )
        """)
        connection.execute("LOCK TABLE fuelops_schema_migration IN EXCLUSIVE MODE")
        for path in sorted(MIGRATIONS.glob("*.sql")):
            body = path.read_bytes()
            checksum = sha256(body).hexdigest()
            row = connection.execute(
                "SELECT checksum FROM fuelops_schema_migration WHERE version = %s",
                (path.name,),
            ).fetchone()
            if row:
                if row[0] != checksum:
                    raise ValueError("migration_checksum_mismatch: " + path.name)
                continue
            # No parameters: psycopg uses the simple protocol for the SQL file.
            connection.execute(body.decode("utf-8"), prepare=False)
            connection.execute(
                "INSERT INTO fuelops_schema_migration (version, checksum) VALUES (%s, %s)",
                (path.name, checksum),
            )
