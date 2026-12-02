"""Explicit PostgreSQL 16 backup/restore drill for disposable synthetic data.

This command is restricted to the repository's documented local CI DSN
(localhost:5432/fuelops_test, user fuelops_test). It creates one short-lived
source schema and one short-lived restore database, verifies restored
migration history, table data and schema objects, then removes both. It never
reads a production DSN or starts a service.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from postgres.migrate import MIGRATIONS, apply_migrations, plan_migrations

_TEST_HOSTS = frozenset(("localhost", "127.0.0.1"))
_TEST_USER = "fuelops_test"
_TEST_DATABASE = "fuelops_test"
_TEST_PORT = 5432
_CLIENT_VERSION = 16


def _parse_test_dsn(dsn):
    """Accept only the explicit loopback synthetic PostgreSQL test DSN."""
    if not isinstance(dsn, str) or not 1 <= len(dsn) <= 2048:
        raise ValueError("backup_restore_test_dsn_invalid")
    try:
        parsed = urlsplit(dsn)
        host = parsed.hostname
        port = parsed.port if parsed.port is not None else _TEST_PORT
        username = unquote(parsed.username or "")
        password = unquote(parsed.password or "")
        database = unquote(parsed.path[1:]) if parsed.path.startswith("/") else ""
    except (TypeError, ValueError):
        raise ValueError("backup_restore_test_dsn_invalid") from None
    if (parsed.scheme not in ("postgres", "postgresql")
            or host not in _TEST_HOSTS
            or port != _TEST_PORT
            or username != _TEST_USER
            or database != _TEST_DATABASE
            or not password
            or parsed.query or parsed.fragment
            or not parsed.netloc):
        raise ValueError("backup_restore_test_dsn_rejected")
    return {
        "host": host,
        "port": port,
        "user": username,
        "password": password,
        "database": database,
    }


def _require_enabled(value):
    if value != "1":
        raise RuntimeError("backup_restore_drill_not_explicitly_enabled")


def _client_major(output):
    match = re.search(r"\b(\d+)(?:\.\d+)+\b", output if isinstance(output, str) else "")
    if match is None:
        raise RuntimeError("backup_restore_client_version_invalid")
    return int(match.group(1))


def _database_url(config, database):
    return (
        "postgresql://" + quote(config["user"], safe="") + ":"
        + quote(config["password"], safe="") + "@" + config["host"]
        + ":" + str(config["port"]) + "/" + quote(database, safe="")
    )


def _client_environment(config):
    env = os.environ.copy()
    for name in (
        "PGHOST", "PGHOSTADDR", "PGPORT", "PGUSER", "PGPASSWORD",
        "PGDATABASE", "PGSERVICE", "PGSERVICEFILE", "PGPASSFILE", "PGOPTIONS",
    ):
        env.pop(name, None)
    env.update({
        "PGHOST": config["host"],
        "PGPORT": str(config["port"]),
        "PGUSER": config["user"],
        "PGPASSWORD": config["password"],
        "PGSSLMODE": "disable",
    })
    return env


def _run_client(command, args, env, *, timeout=120):
    if shutil.which(command) is None:
        raise RuntimeError("backup_restore_postgres_client_missing")
    try:
        result = subprocess.run(
            [command, *args], check=False, capture_output=True, text=True,
            timeout=timeout, env=env,
        )
    except Exception:
        raise RuntimeError("backup_restore_postgres_client_failed") from None
    if result.returncode != 0:
        raise RuntimeError("backup_restore_postgres_client_failed")
    return result.stdout


def _verify_client_versions(env):
    for command in ("pg_dump", "pg_restore"):
        version = _run_client(command, ["--version"], env, timeout=10)
        if _client_major(version) != _CLIENT_VERSION:
            raise RuntimeError("backup_restore_postgres_client_version_mismatch")


def _seed_synthetic_facts(connection):
    with connection.transaction():
        connection.execute(
            "INSERT INTO fuelops_shift_open "
            "(tenant, station, shift_id, product, opening_milli, actor, idempotency_key) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            ("synthetic-tenant", "synthetic-station", "synthetic-shift",
             "diesel", 100000, "synthetic-operator", "synthetic-open"),
        )
        connection.execute(
            "INSERT INTO fuelops_stock_movement "
            "(tenant, station, product, kind, quantity_milli, reference, actor, idempotency_key) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            ("synthetic-tenant", "synthetic-station", "diesel", "RECEIPT",
             100000, "synthetic-delivery", "synthetic-operator", "synthetic-receipt"),
        )
        connection.execute(
            "INSERT INTO fuelops_stock_movement "
            "(tenant, station, product, kind, quantity_milli, reference, actor, idempotency_key) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            ("synthetic-tenant", "synthetic-station", "diesel", "DISPENSE",
             25000, "synthetic-shift", "synthetic-operator", "synthetic-dispense"),
        )
        connection.execute(
            "INSERT INTO fuelops_shift_close "
            "(tenant, station, shift_id, product, opening_milli, closing_milli, "
            "rate_paise, collected_paise, actor, idempotency_key) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            ("synthetic-tenant", "synthetic-station", "synthetic-shift", "diesel",
             100000, 125000, 6000, 150000, "synthetic-operator", "synthetic-close"),
        )
        connection.execute(
            "INSERT INTO fuelops_shift_cash_correction "
            "(tenant, station, shift_id, original_paise, corrected_paise, reason, actor, idempotency_key) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            ("synthetic-tenant", "synthetic-station", "synthetic-shift", 150000,
             149000, "cash_count_error", "synthetic-supervisor", "synthetic-correction"),
        )
        connection.execute(
            "INSERT INTO fuelops_shift_approval "
            "(tenant, station, shift_id, actor, idempotency_key) "
            "VALUES (%s, %s, %s, %s, %s)",
            ("synthetic-tenant", "synthetic-station", "synthetic-shift",
             "synthetic-supervisor", "synthetic-approval"),
        )
        connection.execute(
            "INSERT INTO fuelops_certificate_monitor_inventory "
            "(monitor_id, inspection_kind, interval_seconds, retention_days) "
            "VALUES (%s, %s, %s, %s)",
            ("synthetic-backup-monitor", "server_tls", 60, 30),
        )
        connection.execute(
            "INSERT INTO fuelops_certificate_monitor_inventory_event "
            "(monitor_id, action, config_revision, claim_generation, retention_days) "
            "VALUES (%s, %s, %s, %s, %s)",
            ("synthetic-backup-monitor", "registered", 1, 0, 30),
        )


def _table_snapshot(connection, schema, sql):
    names = [row[0] for row in connection.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = %s AND table_type = 'BASE TABLE' ORDER BY table_name",
        (schema,),
    ).fetchall()]
    snapshot = {}
    for name in names:
        rows = connection.execute(
            sql.SQL("SELECT to_jsonb(t) FROM {}.{} AS t ORDER BY to_jsonb(t)").format(
                sql.Identifier(schema), sql.Identifier(name),
            )
        ).fetchall()
        snapshot[name] = [
            json.dumps(row[0], sort_keys=True, separators=(",", ":"), default=str)
            for row in rows
        ]
    return snapshot


def _schema_snapshot(connection, schema):
    namespace = connection.execute(
        "SELECT oid FROM pg_namespace WHERE nspname = %s", (schema,),
    ).fetchone()
    if namespace is None:
        raise RuntimeError("backup_restore_schema_missing")
    oid = namespace[0]
    indexes = connection.execute(
        "SELECT indexname, indexdef FROM pg_indexes "
        "WHERE schemaname = %s ORDER BY indexname", (schema,),
    ).fetchall()
    triggers = connection.execute(
        "SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid) "
        "FROM pg_trigger AS t JOIN pg_class AS c ON c.oid = t.tgrelid "
        "WHERE c.relnamespace = %s AND NOT t.tgisinternal "
        "ORDER BY c.relname, t.tgname", (oid,),
    ).fetchall()
    constraints = connection.execute(
        "SELECT c.relname, k.conname, pg_get_constraintdef(k.oid) "
        "FROM pg_constraint AS k JOIN pg_class AS c ON c.oid = k.conrelid "
        "WHERE c.relnamespace = %s ORDER BY c.relname, k.conname", (oid,),
    ).fetchall()
    functions = connection.execute(
        "SELECT p.proname, pg_get_function_identity_arguments(p.oid), "
        "pg_get_functiondef(p.oid) FROM pg_proc AS p "
        "WHERE p.pronamespace = %s AND p.prokind = 'f' "
        "ORDER BY p.proname, pg_get_function_identity_arguments(p.oid)", (oid,),
    ).fetchall()
    return {
        "indexes": indexes,
        "triggers": triggers,
        "constraints": constraints,
        "functions": functions,
    }


def _verify_restored_guards_and_sequence(connection, psycopg):
    row = connection.execute(
        "SELECT id FROM fuelops_stock_movement ORDER BY id LIMIT 1"
    ).fetchone()
    connection.commit()
    if row is None:
        raise RuntimeError("backup_restore_seed_missing")
    try:
        with connection.transaction():
            connection.execute(
                "UPDATE fuelops_stock_movement SET reference = %s WHERE id = %s",
                ("synthetic-tamper", row[0]),
            )
    except psycopg.Error as error:
        if getattr(error, "sqlstate", None) != "P0001":
            raise RuntimeError("backup_restore_append_only_guard_missing") from None
    else:
        raise RuntimeError("backup_restore_append_only_guard_missing")

    maximum = connection.execute(
        "SELECT max(id) FROM fuelops_stock_movement"
    ).fetchone()[0]
    connection.commit()
    with connection.transaction():
        new_id = connection.execute(
            "INSERT INTO fuelops_stock_movement "
            "(tenant, station, product, kind, quantity_milli, reference, actor, idempotency_key) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            ("synthetic-tenant", "synthetic-station", "diesel", "RECEIPT",
             1000, "synthetic-post-restore", "synthetic-operator", "synthetic-post-restore"),
        ).fetchone()[0]
    if new_id <= maximum:
        raise RuntimeError("backup_restore_identity_sequence_invalid")


def run_backup_restore_drill(dsn, *, enabled):
    """Run a schema-scoped custom-format dump and isolated database restore."""
    _require_enabled(enabled)
    config = _parse_test_dsn(dsn)
    try:
        import psycopg
        from psycopg import sql
    except ImportError:
        raise RuntimeError("backup_restore_psycopg_unavailable") from None

    env = _client_environment(config)
    _verify_client_versions(env)
    schema = "fuelops_backup_" + uuid.uuid4().hex
    target_database = "fuelops_restore_" + uuid.uuid4().hex
    source_admin = database_admin = None
    source = target = None
    schema_created = database_created = False
    try:
        source_admin = psycopg.connect(dsn, autocommit=True)
        database_admin = psycopg.connect(
            _database_url(config, "postgres"), autocommit=True,
        )
        server_version = int(database_admin.execute(
            "SHOW server_version_num"
        ).fetchone()[0])
        if server_version // 10000 != _CLIENT_VERSION:
            raise RuntimeError("backup_restore_server_version_mismatch")

        source_admin.execute(
            sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema))
        )
        schema_created = True
        source = psycopg.connect(dsn)
        source.execute(
            sql.SQL("SET search_path TO {}").format(sql.Identifier(schema))
        )
        source.commit()
        apply_migrations(source, expected_schema=schema)
        _seed_synthetic_facts(source)
        source_snapshot = _table_snapshot(source, schema, sql)
        source_shape = _schema_snapshot(source, schema)
        source.commit()
        source_plan = plan_migrations(source, expected_schema=schema)
        source.commit()
        if source_plan["status"] != "current":
            raise RuntimeError("backup_restore_source_migrations_not_current")

        with tempfile.TemporaryDirectory(prefix="fuelops-backup-restore-") as directory:
            archive = Path(directory) / "fuelops-synthetic.dump"
            _run_client("pg_dump", [
                "--no-password", "--format=custom", "--no-owner", "--no-acl",
                "--schema", schema, "--file", str(archive),
                "--dbname", config["database"],
            ], env)
            if not archive.is_file() or archive.stat().st_size <= 0:
                raise RuntimeError("backup_restore_archive_invalid")

            database_admin.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target_database))
            )
            database_created = True
            _run_client("pg_restore", [
                "--no-password", "--exit-on-error", "--no-owner", "--no-acl",
                "--dbname", target_database, str(archive),
            ], env)
            target = psycopg.connect(_database_url(config, target_database))
            target.execute(
                sql.SQL("SET search_path TO {}").format(sql.Identifier(schema))
            )
            target.commit()
            target_plan = plan_migrations(target, expected_schema=schema)
            target.commit()
            if target_plan["status"] != "current":
                raise RuntimeError("backup_restore_target_migrations_invalid")
            restored_snapshot = _table_snapshot(target, schema, sql)
            restored_shape = _schema_snapshot(target, schema)
            target.commit()
            if source_snapshot != restored_snapshot:
                raise RuntimeError("backup_restore_table_data_mismatch")
            if source_shape != restored_shape:
                raise RuntimeError("backup_restore_schema_shape_mismatch")
            _verify_restored_guards_and_sequence(target, psycopg)

            return {
                "event": "fuelops_synthetic_postgres_backup_restore_v1",
                "status": "passed",
                "migration_count": len(source_plan["applied"]),
                "table_count": len(source_snapshot),
                "row_count": sum(len(rows) for rows in source_snapshot.values()),
                "index_count": len(source_shape["indexes"]),
                "trigger_count": len(source_shape["triggers"]),
                "function_count": len(source_shape["functions"]),
                "archive_bytes": archive.stat().st_size,
                "restored_identity_sequence": "verified",
                "append_only_guard": "verified",
            }
    finally:
        if target is not None:
            target.close()
        if source is not None:
            source.close()
        try:
            if database_created and database_admin is not None:
                database_admin.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(target_database))
                )
        finally:
            try:
                if schema_created and source_admin is not None:
                    source_admin.execute(
                        sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema))
                    )
            finally:
                if database_admin is not None:
                    database_admin.close()
                if source_admin is not None:
                    source_admin.close()


def main():
    try:
        result = run_backup_restore_drill(
            os.environ.get("FUELOPS_POSTGRES_DSN"),
            enabled=os.environ.get("FUELOPS_BACKUP_RESTORE_DRILL"),
        )
    except Exception:
        raise SystemExit("synthetic_backup_restore_drill_failed") from None
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
