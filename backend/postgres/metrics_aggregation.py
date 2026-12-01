"""Bounded PostgreSQL-backed aggregation of synthetic worker pool metrics.

Each process publishes one latest snapshot under a fresh opaque UUID. This is
operational telemetry, not an audit log. Reconciliation tumbling-window
counters remain process-local and are deliberately not summed here.
"""
import json
from uuid import UUID

from postgres.metrics_exposition import render_prometheus_pool_metrics

_TABLE = "fuelops_operations_metrics_worker_snapshot"
_MIN_STALE_SECONDS = 5
_MAX_STALE_SECONDS = 3600
_MAX_WORKERS = 128
_POOL_COUNTERS = (
    "acquisitions", "created", "reused", "waits", "acquire_timeouts",
    "connect_failures", "discarded", "closed_idle",
)
_POOL_GAUGES = ("total", "idle", "leased", "creating", "waiting")


def _worker_id(value):
    if not isinstance(value, str):
        raise ValueError("worker_instance_id_invalid")
    try:
        normalized = str(UUID(value))
    except (ValueError, AttributeError, TypeError):
        raise ValueError("worker_instance_id_invalid") from None
    if normalized != value:
        raise ValueError("worker_instance_id_invalid")
    return normalized


def _stale_seconds(value):
    if (type(value) is not int
            or not _MIN_STALE_SECONDS <= value <= _MAX_STALE_SECONDS):
        raise ValueError("stale_after_seconds_invalid")
    return value


def _max_workers(value):
    if type(value) is not int or not 1 <= value <= _MAX_WORKERS:
        raise ValueError("max_workers_invalid")
    return value


def _validated_snapshot(snapshot):
    if type(snapshot) is not dict:
        raise ValueError("invalid_pool_metrics_snapshot")
    # Reuse the strict single-process schema and bounds before persistence.
    render_prometheus_pool_metrics(snapshot)
    if snapshot["closed"]:
        raise ValueError("closed_worker_snapshot")
    try:
        return json.dumps(
            snapshot, sort_keys=True, separators=(",", ":"), allow_nan=False,
        )
    except (TypeError, ValueError):
        raise ValueError("invalid_pool_metrics_snapshot") from None


def publish_worker_snapshot(
    connection, worker_instance_id, pool_snapshot, *, stale_after_seconds=90,
):
    """Atomically replace one worker snapshot and prune expired instances.

    worker_instance_id must be a fresh random UUID for this process lifetime.
    The database clock owns freshness; caller clocks and request values are
    never accepted.
    """
    worker_id = _worker_id(worker_instance_id)
    stale_seconds = _stale_seconds(stale_after_seconds)
    encoded = _validated_snapshot(pool_snapshot)
    with connection.transaction():
        connection.execute(
            "DELETE FROM " + _TABLE +
            " WHERE captured_at < clock_timestamp() - (%s * INTERVAL '1 second')",
            (stale_seconds,),
        )
        connection.execute(
            "INSERT INTO " + _TABLE +
            " (worker_instance_id, captured_at, pool_snapshot)"
            " VALUES (%s, clock_timestamp(), %s::jsonb)"
            " ON CONFLICT (worker_instance_id) DO UPDATE"
            " SET captured_at = EXCLUDED.captured_at,"
            " pool_snapshot = EXCLUDED.pool_snapshot",
            (worker_id, encoded),
        )


def retire_worker_snapshot(connection, worker_instance_id):
    """Remove one process snapshot during graceful worker shutdown."""
    worker_id = _worker_id(worker_instance_id)
    with connection.transaction():
        connection.execute(
            "DELETE FROM " + _TABLE + " WHERE worker_instance_id = %s",
            (worker_id,),
        )


def aggregate_worker_snapshots(
    connection, *, stale_after_seconds=90, max_workers=128,
):
    """Return the sum of fresh pool snapshots and the contributing worker count.

    A result above max_workers fails closed instead of silently truncating.
    No active workers also fails closed; zero is not presented as a healthy
    cluster snapshot. JSONB is revalidated before any value is aggregated.
    """
    stale_seconds = _stale_seconds(stale_after_seconds)
    worker_limit = _max_workers(max_workers)
    with connection.transaction():
        rows = connection.execute(
            "SELECT pool_snapshot FROM " + _TABLE +
            " WHERE captured_at >= clock_timestamp() - (%s * INTERVAL '1 second')"
            " ORDER BY worker_instance_id LIMIT %s",
            (stale_seconds, worker_limit + 1),
        ).fetchall()
    if len(rows) > worker_limit:
        raise ValueError("active_worker_limit_exceeded")
    if not rows:
        raise ValueError("no_active_worker_snapshots")

    totals = {
        "max_size": 0,
        "total": 0,
        "idle": 0,
        "leased": 0,
        "creating": 0,
        "waiting": 0,
        "closed": False,
        "counters": {key: 0 for key in _POOL_COUNTERS},
    }
    for row in rows:
        try:
            snapshot = row[0]
        except (IndexError, KeyError, TypeError):
            raise ValueError("worker_snapshot_invalid") from None
        if isinstance(snapshot, str):
            try:
                snapshot = json.loads(snapshot)
            except (ValueError, TypeError):
                raise ValueError("worker_snapshot_invalid") from None
        if type(snapshot) is not dict:
            raise ValueError("worker_snapshot_invalid")
        render_prometheus_pool_metrics(snapshot)
        if snapshot["closed"]:
            raise ValueError("closed_worker_snapshot")
        totals["max_size"] += snapshot["max_size"]
        for key in _POOL_GAUGES:
            totals[key] += snapshot[key]
        for key in _POOL_COUNTERS:
            totals["counters"][key] += snapshot["counters"][key]

    render_prometheus_pool_metrics(
        totals,
        worker_count=len(rows),
        max_pool_size=32 * worker_limit,
    )
    return {"pool_snapshot": totals, "worker_count": len(rows)}
