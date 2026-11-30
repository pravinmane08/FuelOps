"""Read-only preflight for checksum-pinned PostgreSQL reference migrations.

The caller owns the connection and selects the schema. This module never
opens a connection, changes search_path, or executes DDL/DML.
"""
from hashlib import sha256
from pathlib import Path
import re

MIGRATIONS = Path(__file__).with_name("migrations")
_FILENAME = re.compile(r"(?P<version>[0-9]{4})_[a-z0-9]+(?:_[a-z0-9]+)*\.sql\Z")
_SCHEMA = re.compile(r"[a-z][a-z0-9_]{0,62}\Z")


def _migration_files(directory):
    paths = sorted(directory.glob("*.sql"), key=lambda path: path.name)
    entries = []
    blockers = []
    versions = set()

    for path in paths:
        match = _FILENAME.fullmatch(path.name)
        if match is None:
            blockers.append("migration_filename_invalid:" + path.name)
            continue
        version = match.group("version")
        if version in versions:
            blockers.append("migration_version_duplicate:" + version)
            continue
        versions.add(version)
        body = path.read_bytes()
        entries.append({
            "version": version,
            "name": path.name,
            "checksum": sha256(body).hexdigest(),
        })

    if not paths:
        blockers.append("migration_directory_empty")
    entries.sort(key=lambda entry: (int(entry["version"]), entry["name"]))
    return entries, blockers


def plan_migrations(connection, *, expected_schema, migration_dir=MIGRATIONS):
    """Return a read-only, deterministic migration preflight plan.

    The active schema must match the caller-supplied expected schema exactly
    before migration history is queried. Numeric version gaps are allowed
    because reserved version numbers are common; applied migrations must
    nevertheless form an ordered prefix of the local files.
    """
    if not isinstance(expected_schema, str) or not _SCHEMA.fullmatch(expected_schema):
        raise ValueError("migration_expected_schema_invalid")

    entries, blockers = _migration_files(Path(migration_dir))
    row = connection.execute(
        "SELECT current_schema(), "
        "CASE WHEN current_schema() IS NULL THEN NULL "
        "ELSE to_regclass(format('%I.%I', current_schema(), 'fuelops_schema_migration')) END"
    ).fetchone()
    if not row or not row[0]:
        blockers.append("migration_schema_unavailable")
        current_schema = None
        history_exists = False
    else:
        current_schema, history_relation = row
        history_exists = history_relation is not None

    if current_schema != expected_schema:
        blockers.append("migration_schema_mismatch")
        history_exists = False

    history_rows = []
    if history_exists:
        history_rows = connection.execute(
            "SELECT version, checksum FROM fuelops_schema_migration ORDER BY version"
        ).fetchall()

    by_name = {entry["name"]: entry for entry in entries}
    applied = {}
    for history_row in history_rows:
        name, checksum = history_row
        if not isinstance(name, str) or not isinstance(checksum, str):
            blockers.append("migration_history_invalid")
            continue
        if name in applied:
            blockers.append("migration_history_duplicate:" + name)
            continue
        applied[name] = checksum
        entry = by_name.get(name)
        if entry is None:
            blockers.append("migration_file_missing:" + name)
        elif checksum != entry["checksum"]:
            blockers.append("migration_checksum_mismatch:" + name)

    applied_names = set(applied)
    first_pending = None
    for entry in entries:
        if entry["name"] not in applied_names:
            if first_pending is None:
                first_pending = entry["name"]
        elif first_pending is not None:
            blockers.append("migration_order_gap:" + first_pending)
            first_pending = None

    pending = tuple(entry["name"] for entry in entries if entry["name"] not in applied_names)
    known_applied = tuple(entry["name"] for entry in entries if entry["name"] in applied_names)
    unique_blockers = tuple(dict.fromkeys(blockers))
    status = "blocked" if unique_blockers else ("pending" if pending else "current")
    return {
        "schema": current_schema,
        "status": status,
        "applied": known_applied,
        "pending": pending,
        "blockers": unique_blockers,
        "checksums": {entry["name"]: entry["checksum"] for entry in entries},
    }
