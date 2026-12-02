"""Disposable PostgreSQL 16 point-in-time recovery drill.

The drill starts two local-only containers from the already available
postgres:16 image, takes a physical base backup, archives WAL, and restores
to a named synthetic restore point. It never reads a DSN or contacts a
production endpoint.
"""
import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

_IMAGE = "postgres:16"
_USER = "fuelops_pitr_test"
_DATABASE = "fuelops_pitr_test"
_PASSWORD_PREFIX = "synthetic-pitr-"
_SOURCE_PORT = 55432
_RESTORE_PORT = 55433
_RESTORE_POINT = "fuelops_pitr_cutoff"
_READY_SECONDS = 60
_ARCHIVE_SECONDS = 45
_RECOVERY_SECONDS = 120


def _require_enabled(value):
    if value != "1":
        raise RuntimeError("pitr_drill_not_explicitly_enabled")


def _run_docker(args, *, timeout=30, check=True):
    if not isinstance(args, (list, tuple)) or not args:
        raise RuntimeError("pitr_docker_command_invalid")
    if any(not isinstance(item, str) or not item or "\x00" in item for item in args):
        raise RuntimeError("pitr_docker_command_invalid")
    try:
        result = subprocess.run(
            ["docker", *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("pitr_docker_timeout") from None
    except Exception:
        raise RuntimeError("pitr_docker_command_failed") from None
    if check and result.returncode != 0:
        error_text = (result.stderr or "").lower()
        if "password authentication failed" in error_text:
            category = "authentication"
        elif "permission denied" in error_text:
            category = "permission"
        elif "connection refused" in error_text:
            category = "connection"
        elif "does not exist" in error_text or "no such container" in error_text:
            category = "missing_resource"
        elif "no space left" in error_text:
            category = "capacity"
        else:
            category = "other"
        raise RuntimeError("pitr_docker_command_failed_" + category)
    return result


def _sql(container, port, password, statement, *, timeout=15):
    result = _run_docker(
        [
            "exec", "--user", "postgres", "--env", "PGPASSWORD=" + password,
            container, "psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
            "-h", "127.0.0.1", "-p", str(port), "-U", _USER,
            "-d", _DATABASE, "-c", statement,
        ],
        timeout=timeout,
    )
    return result.stdout.strip()


def _wait_ready(container, port, *, timeout=_READY_SECONDS):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = _run_docker(
            [
                "exec", "--user", "postgres", container, "pg_isready",
                "-h", "127.0.0.1", "-p", str(port), "-U", _USER, "-d", _DATABASE,
            ],
            timeout=5,
            check=False,
        )
        if result.returncode == 0:
            return
        time.sleep(0.5)
    raise RuntimeError("pitr_database_ready_timeout")


def _is_wal_name(value):
    return (
        isinstance(value, str)
        and len(value) == 24
        and all(ch in "0123456789ABCDEF" for ch in value)
    )


def _parse_archive_state(value):
    if not isinstance(value, str) or "|" not in value or len(value) > 96:
        raise RuntimeError("pitr_archive_state_invalid")
    count, wal_name = value.split("|", 1)
    if not count.isdigit() or len(count) > 12:
        raise RuntimeError("pitr_archive_state_invalid")
    if wal_name and not _is_wal_name(wal_name):
        raise RuntimeError("pitr_archive_state_invalid")
    return int(count), wal_name


def _wait_for_archive(
    container, password, previous_count, target_wal, *, timeout=_ARCHIVE_SECONDS
):
    if not _is_wal_name(target_wal):
        raise RuntimeError("pitr_target_wal_invalid")
    deadline = time.monotonic() + timeout
    query = (
        "SELECT archived_count::text || '|' || "
        "COALESCE(last_archived_wal, '') FROM pg_stat_archiver"
    )
    while time.monotonic() < deadline:
        state = _parse_archive_state(_sql(container, _SOURCE_PORT, password, query))
        if state[0] > previous_count and state[1] and state[1] >= target_wal:
            return state[0] - previous_count
        time.sleep(0.5)
    raise RuntimeError("pitr_wal_archive_timeout")


def _wait_for_promotion(container, password, *, timeout=_RECOVERY_SECONDS):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = _run_docker(
            [
                "exec", "--user", "postgres", "--env", "PGPASSWORD=" + password,
                container, "psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
                "-h", "127.0.0.1", "-p", str(_RESTORE_PORT), "-U", _USER,
                "-d", _DATABASE, "-c", "SELECT pg_is_in_recovery()",
            ],
            timeout=5,
            check=False,
        )
        if result.returncode == 0 and result.stdout.strip() == "f":
            return
        time.sleep(0.5)
    raise RuntimeError("pitr_recovery_target_not_reached")


def _verify_recovery_snapshot(before_rows, after_rows, recovery_state):
    if before_rows != "1" or after_rows != "0" or recovery_state != "f":
        raise RuntimeError("pitr_recovery_snapshot_mismatch")
    return {
        "before_target_rows": 1,
        "after_target_rows": 0,
        "promoted": True,
    }


def _start_source(name, source_data, wal_archive, basebackup, password):
    _run_docker(
        [
            "run", "--detach", "--pull=never", "--name", name, "--network", "host",
            "--env", "POSTGRES_USER=" + _USER,
            "--env", "POSTGRES_PASSWORD=" + password,
            "--env", "POSTGRES_DB=" + _DATABASE,
            "--volume", str(source_data) + ":/var/lib/postgresql/data",
            "--volume", str(wal_archive) + ":/var/lib/postgresql/wal_archive",
            "--volume", str(basebackup) + ":/var/lib/postgresql/basebackup",
            _IMAGE,
            "-c", "port=" + str(_SOURCE_PORT),
            "-c", "listen_addresses=127.0.0.1",
            "-c", "wal_level=replica",
            "-c", "archive_mode=on",
            "-c", "archive_timeout=1s",
            "-c", "max_wal_senders=5",
            "-c", "archive_command=cp %p /var/lib/postgresql/wal_archive/%f",
        ],
        timeout=60,
    )


def _take_base_backup(source, password):
    _run_docker(
        [
            "exec", "--user", "0", source, "chown", "-R", "postgres:postgres",
            "/var/lib/postgresql/wal_archive", "/var/lib/postgresql/basebackup",
        ],
        timeout=15,
    )
    _run_docker(
        [
            "exec", "--user", "postgres", "--env", "PGPASSWORD=" + password,
            source, "pg_basebackup", "--host", "127.0.0.1",
            "--port", str(_SOURCE_PORT), "--username", _USER,
            "--pgdata", "/var/lib/postgresql/basebackup",
            "--format", "plain", "--wal-method", "stream", "--checkpoint", "fast",
        ],
        timeout=180,
    )


def _configure_recovery(source, workdir):
    config = workdir / "pitr-recovery.conf"
    config.write_text(
        "\nrestore_command = 'cp /var/lib/postgresql/wal_archive/%f %p'\n"
        "recovery_target_name = '" + _RESTORE_POINT + "'\n"
        "recovery_target_action = 'promote'\n"
        "recovery_target_inclusive = 'off'\n"
        "recovery_target_timeline = 'current'\n"
        "port = " + str(_RESTORE_PORT) + "\n"
        "listen_addresses = '127.0.0.1'\n",
        encoding="utf-8",
    )
    signal = workdir / "recovery.signal"
    signal.write_text("", encoding="utf-8")
    _run_docker(["cp", str(config), source + ":/tmp/fuelops-pitr-recovery.conf"])
    _run_docker(["cp", str(signal), source + ":/tmp/fuelops-pitr-recovery.signal"])
    _run_docker(
        [
            "exec", "--user", "0", source, "sh", "-c",
            "cat /tmp/fuelops-pitr-recovery.conf >> "
            "/var/lib/postgresql/basebackup/postgresql.auto.conf && "
            "cp /tmp/fuelops-pitr-recovery.signal "
            "/var/lib/postgresql/basebackup/recovery.signal && "
            "chown postgres:postgres "
            "/var/lib/postgresql/basebackup/postgresql.auto.conf "
            "/var/lib/postgresql/basebackup/recovery.signal",
        ],
        timeout=15,
    )


def _start_restore(name, basebackup, wal_archive):
    _run_docker(
        [
            "run", "--detach", "--pull=never", "--name", name, "--network", "host",
            "--volume", str(basebackup) + ":/var/lib/postgresql/data",
            "--volume", str(wal_archive) + ":/var/lib/postgresql/wal_archive",
            _IMAGE,
        ],
        timeout=60,
    )


def run_pitr_drill(*, enabled):
    """Run one isolated named-restore-point drill; requires an explicit opt-in."""
    _require_enabled(enabled)
    if shutil.which("docker") is None:
        raise RuntimeError("pitr_docker_unavailable")
    print("pitr_stage=image_preflight", flush=True)
    _run_docker(["image", "inspect", _IMAGE], timeout=10)

    suffix = uuid.uuid4().hex[:12]
    source = "fuelops-pitr-source-" + suffix
    restore = "fuelops-pitr-restore-" + suffix
    password = _PASSWORD_PREFIX + uuid.uuid4().hex
    containers = (restore, source)

    with tempfile.TemporaryDirectory(prefix="fuelops-pitr-") as temporary:
        workdir = Path(temporary)
        source_data = workdir / "source-data"
        wal_archive = workdir / "wal-archive"
        basebackup = workdir / "basebackup"
        for directory in (source_data, wal_archive, basebackup):
            directory.mkdir(mode=0o700)

        try:
            print("pitr_stage=source_start", flush=True)
            _start_source(source, source_data, wal_archive, basebackup, password)
            print("pitr_stage=source_ready", flush=True)
            _wait_ready(source, _SOURCE_PORT)
            print("pitr_stage=base_backup", flush=True)
            _take_base_backup(source, password)

            archive_query = (
                "SELECT archived_count::text || '|' || "
                "COALESCE(last_archived_wal, '') FROM pg_stat_archiver"
            )
            print("pitr_stage=archive_baseline", flush=True)
            print("pitr_stage=archive_state_read", flush=True)
            archive_state = _sql(source, _SOURCE_PORT, password, archive_query)
            print("pitr_stage=archive_state_received", flush=True)
            print("pitr_archive_state=" + archive_state, flush=True)
            baseline_count, _ = _parse_archive_state(archive_state)
            print("pitr_stage=archive_state_parsed", flush=True)

            print("pitr_stage=create_probe", flush=True)
            _sql(
                source, _SOURCE_PORT, password,
                "CREATE TABLE pitr_probe (marker text PRIMARY KEY)",
            )
            print("pitr_stage=pre_target_marker", flush=True)
            _sql(
                source, _SOURCE_PORT, password,
                "INSERT INTO pitr_probe(marker) VALUES ('before_restore_point')",
            )
            print("pitr_stage=create_restore_point", flush=True)
            _sql(
                source, _SOURCE_PORT, password,
                "SELECT pg_create_restore_point('" + _RESTORE_POINT + "')",
            )
            print("pitr_stage=post_target_marker", flush=True)
            _sql(
                source, _SOURCE_PORT, password,
                "INSERT INTO pitr_probe(marker) VALUES ('after_restore_point')",
            )
            print("pitr_stage=target_wal", flush=True)
            target_wal = _sql(
                source, _SOURCE_PORT, password,
                "SELECT pg_walfile_name(pg_current_wal_lsn())",
            )
            print("pitr_stage=switch_wal", flush=True)
            _sql(source, _SOURCE_PORT, password, "SELECT pg_switch_wal()")
            print("pitr_stage=wait_for_archive", flush=True)
            archived_segments = _wait_for_archive(
                source, password, baseline_count, target_wal
            )

            print("pitr_stage=configure_recovery", flush=True)
            _configure_recovery(source, workdir)
            print("pitr_stage=stop_source", flush=True)
            _run_docker(["stop", "--time", "5", source], timeout=15)
            print("pitr_stage=start_restore", flush=True)
            _start_restore(restore, basebackup, wal_archive)
            print("pitr_stage=wait_for_promotion", flush=True)
            _wait_for_promotion(restore, password)

            print("pitr_stage=verify_recovery", flush=True)
            before_rows = _sql(
                restore, _RESTORE_PORT, password,
                "SELECT count(*)::text FROM pitr_probe "
                "WHERE marker = 'before_restore_point'",
            )
            after_rows = _sql(
                restore, _RESTORE_PORT, password,
                "SELECT count(*)::text FROM pitr_probe "
                "WHERE marker = 'after_restore_point'",
            )
            recovery_state = _sql(
                restore, _RESTORE_PORT, password, "SELECT pg_is_in_recovery()"
            )
            verified = _verify_recovery_snapshot(before_rows, after_rows, recovery_state)
            return {
                "event": "fuelops_synthetic_postgres_pitr_v1",
                "result": "passed",
                "postgres_major": 16,
                "archived_wal_segments": archived_segments,
                **verified,
            }
        finally:
            for name in containers:
                _run_docker(["rm", "--force", name], timeout=20, check=False)
            if hasattr(os, "getuid") and hasattr(os, "getgid"):
                _run_docker(
                    [
                        "run", "--rm", "--pull=never", "--network", "none",
                        "--user", "0", "--volume", str(workdir) + ":/work",
                        _IMAGE, "chown", "-R",
                        str(os.getuid()) + ":" + str(os.getgid()), "/work",
                    ],
                    timeout=30,
                    check=False,
                )


def main():
    try:
        result = run_pitr_drill(enabled=os.environ.get("FUELOPS_PITR_DRILL"))
    except RuntimeError as error:
        reason = str(error)
        if reason.startswith("pitr_") and reason.isascii() and len(reason) <= 80:
            raise SystemExit(reason) from None
        raise SystemExit("synthetic_pitr_drill_failed") from None
    except Exception:
        raise SystemExit("synthetic_pitr_drill_failed") from None
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
