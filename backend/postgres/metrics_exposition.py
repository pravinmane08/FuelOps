"""Strict, secret-safe Prometheus text exposition for synthetic process metrics.

This module only formats caller-supplied snapshots. It opens no socket, does
not scrape dependencies and does not expose an HTTP endpoint.
"""
import math


_POOL_GAUGES = (
    ("max_size", "fuelops_postgres_pool_max_size",
     "Configured maximum number of PostgreSQL connections."),
    ("total", "fuelops_postgres_pool_connections",
     "Current PostgreSQL connections including reservations."),
    ("idle", "fuelops_postgres_pool_idle_connections",
     "Current idle PostgreSQL connections."),
    ("leased", "fuelops_postgres_pool_leased_connections",
     "Current leased PostgreSQL connections."),
    ("creating", "fuelops_postgres_pool_creating_connections",
     "PostgreSQL connection reservations being created."),
    ("waiting", "fuelops_postgres_pool_waiting_connections",
     "Callers currently waiting for PostgreSQL pool capacity."),
    ("closed", "fuelops_postgres_pool_closed",
     "Whether the process-local PostgreSQL pool is closed."),
)

_POOL_COUNTERS = (
    ("acquisitions", "fuelops_postgres_pool_acquisitions_total",
     "Successful PostgreSQL connection acquisitions."),
    ("created", "fuelops_postgres_pool_connections_created_total",
     "PostgreSQL connections successfully created."),
    ("reused", "fuelops_postgres_pool_connections_reused_total",
     "Idle PostgreSQL connections successfully reused."),
    ("waits", "fuelops_postgres_pool_waits_total",
     "Waits for PostgreSQL pool capacity."),
    ("acquire_timeouts", "fuelops_postgres_pool_acquire_timeouts_total",
     "PostgreSQL pool acquisition timeouts."),
    ("connect_failures", "fuelops_postgres_pool_connect_failures_total",
     "PostgreSQL connection factory failures."),
    ("discarded", "fuelops_postgres_pool_discarded_connections_total",
     "PostgreSQL connections discarded instead of reused."),
    ("closed_idle", "fuelops_postgres_pool_closed_idle_connections_total",
     "Idle PostgreSQL connections closed during pool shutdown."),
)

_OUTCOMES = ("conflict", "non_fresh", "not_observed", "unavailable")
_MAX_INTEGER = (1 << 63) - 1
_POOL_KEYS = {
    "max_size", "total", "idle", "leased", "creating", "waiting",
    "closed", "counters",
}
_COUNTER_KEYS = {key for key, _, _ in _POOL_COUNTERS}
_MONITOR_KEYS = {"threshold", "window_seconds", "window_active", "counts"}


def _mapping(value, expected, error_code):
    if type(value) is not dict or set(value) != expected:
        raise ValueError(error_code)
    return value


def _integer(value, error_code, *, minimum=0, maximum=_MAX_INTEGER):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(error_code)
    return value


def _seconds(value, error_code):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or not 0 < value <= 3600):
        raise ValueError(error_code)
    return value


def _sample(lines, name, kind, help_text, value):
    lines.extend((
        f"# HELP {name} {help_text}",
        f"# TYPE {name} {kind}",
        f"{name} {value}",
    ))


def _number(value):
    if type(value) is int:
        return str(value)
    return format(value, ".15g")


def _validate_pool(snapshot, *, max_size_limit=32):
    snapshot = _mapping(snapshot, _POOL_KEYS, "invalid_pool_metrics_snapshot")
    maximum = _integer(
        snapshot["max_size"], "invalid_pool_metrics_snapshot",
        minimum=1, maximum=max_size_limit,
    )
    gauges = {
        key: _integer(snapshot[key], "invalid_pool_metrics_snapshot")
        for key in ("total", "idle", "leased", "creating", "waiting")
    }
    if (type(snapshot["closed"]) is not bool or
            gauges["total"] > maximum or
            gauges["idle"] + gauges["leased"] + gauges["creating"] != gauges["total"]):
        raise ValueError("invalid_pool_metrics_snapshot")
    counters = _mapping(
        snapshot["counters"], _COUNTER_KEYS, "invalid_pool_metrics_snapshot",
    )
    counters = {
        key: _integer(value, "invalid_pool_metrics_snapshot")
        for key, value in counters.items()
    }
    if counters["acquisitions"] != counters["created"] + counters["reused"]:
        raise ValueError("invalid_pool_metrics_snapshot")
    return maximum, gauges, snapshot["closed"], counters


def _validate_monitor(snapshot):
    snapshot = _mapping(snapshot, _MONITOR_KEYS, "invalid_reconciliation_metrics_snapshot")
    threshold = _integer(
        snapshot["threshold"], "invalid_reconciliation_metrics_snapshot",
        minimum=1, maximum=1000,
    )
    window_seconds = _seconds(
        snapshot["window_seconds"], "invalid_reconciliation_metrics_snapshot",
    )
    if type(snapshot["window_active"]) is not bool:
        raise ValueError("invalid_reconciliation_metrics_snapshot")
    counts = _mapping(
        snapshot["counts"], set(_OUTCOMES),
        "invalid_reconciliation_metrics_snapshot",
    )
    counts = {
        outcome: _integer(
            counts[outcome], "invalid_reconciliation_metrics_snapshot",
            maximum=threshold,
        )
        for outcome in _OUTCOMES
    }
    if not snapshot["window_active"] and any(counts.values()):
        raise ValueError("invalid_reconciliation_metrics_snapshot")
    return threshold, window_seconds, snapshot["window_active"], counts


def render_prometheus_pool_metrics(
    pool_snapshot, *, worker_count=None, max_pool_size=32,
):
    """Render a fixed-schema PostgreSQL pool snapshot.

    worker_count is supplied only by the bounded cross-worker aggregator.
    The default remains one process-local pool and preserves the original
    exposition contract.
    """
    if (type(max_pool_size) is not int or not 1 <= max_pool_size <= 4096):
        raise ValueError("invalid_pool_metrics_limit")
    maximum, gauges, closed, counters = _validate_pool(
        pool_snapshot, max_size_limit=max_pool_size,
    )
    lines = []
    _sample(lines, "fuelops_postgres_pool_max_size", "gauge",
            "Configured maximum number of PostgreSQL connections.", maximum)
    for key, name, help_text in _POOL_GAUGES[1:]:
        value = int(closed) if key == "closed" else gauges[key]
        _sample(lines, name, "gauge", help_text, value)

    for key, name, help_text in _POOL_COUNTERS:
        _sample(lines, name, "counter", help_text, counters[key])

    if worker_count is not None:
        worker_count = _integer(
            worker_count, "invalid_pool_metrics_worker_count",
            minimum=1, maximum=128,
        )
        _sample(
            lines, "fuelops_postgres_pool_workers", "gauge",
            "Live worker instances contributing PostgreSQL pool metrics.",
            worker_count,
        )
    return "\n".join(lines) + "\n"


def render_prometheus_metrics(
    pool_snapshot, reconciliation_snapshot, *, worker_count=None, max_pool_size=32,
):
    """Render trusted pool metrics and a separately scoped local monitor snapshot."""
    lines = render_prometheus_pool_metrics(
        pool_snapshot, worker_count=worker_count, max_pool_size=max_pool_size,
    ).rstrip("\n").splitlines()
    threshold, window_seconds, active, counts = _validate_monitor(
        reconciliation_snapshot,
    )

    _sample(lines, "fuelops_reconciliation_alert_threshold", "gauge",
            "Configured adverse reconciliation outcomes required to alert.", threshold)
    _sample(lines, "fuelops_reconciliation_alert_window_seconds", "gauge",
            "Configured process-local reconciliation alert window in seconds.",
            _number(window_seconds))
    _sample(lines, "fuelops_reconciliation_alert_window_active", "gauge",
            "Whether the process-local reconciliation alert window has started.",
            int(active))

    name = "fuelops_reconciliation_alert_window_observations"
    lines.extend((
        f"# HELP {name} Saturating observations in the current process-local window.",
        f"# TYPE {name} gauge",
    ))
    for outcome in _OUTCOMES:
        lines.append(f'{name}{{outcome="{outcome}"}} {counts[outcome]}')

    return "\n".join(lines) + "\n"
