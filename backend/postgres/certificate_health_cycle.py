"""Caller-owned orchestration for bounded certificate-health monitoring cycles.

The host owns scheduler cadence and resource lifecycle. This module performs
one synchronous cycle, starts no thread or timer, and opens no network socket.
"""
import math
import re
import threading
import uuid


_EVENT = "fuelops_certificate_health_cycle_v1"
_MAX_MONITORS = 128
_MAX_DELIVERY_LIMIT = 100
_STATES = frozenset(("unknown", "healthy", "warning", "unhealthy"))
_SKIP_TRANSITIONS = frozenset(("already_running", "clock_invalid", "not_due"))
_SUCCESS_TRANSITIONS = frozenset(("unchanged", "alert", "recovered"))
_MONITOR_FIELDS = frozenset((
    "checked", "state", "transition", "persisted", "inspection_failed",
))
_DELIVERY_FIELDS = frozenset((
    "event", "observed", "new_confirmations", "new_receipts",
))


def _remaining(deadline):
    value = deadline.remaining()
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value <= 0):
        raise ValueError("certificate_health_cycle_deadline_invalid")
    return float(value)


def _valid_monitor_result(value):
    if type(value) is not dict:
        return False
    keys = set(value)
    if not _MONITOR_FIELDS.issubset(keys) or keys - (_MONITOR_FIELDS | {"queued"}):
        return False
    if (type(value["checked"]) is not bool
            or value["state"] not in _STATES
            or not isinstance(value["transition"], str)
            or type(value["persisted"]) is not bool
            or type(value["inspection_failed"]) is not bool):
        return False
    transition = value["transition"]
    if not value["checked"]:
        return (
            transition in _SKIP_TRANSITIONS
            and not value["persisted"]
            and not value["inspection_failed"]
            and "queued" not in value
        )
    if transition == "persistence_failed":
        return not value["persisted"] and "queued" not in value
    if transition not in _SUCCESS_TRANSITIONS or not value["persisted"]:
        return False
    queued = value.get("queued")
    return (
        type(queued) is bool
        and queued == (transition in {"alert", "recovered"})
    )


def _valid_delivery_result(value, limit):
    if type(value) is not dict or set(value) != _DELIVERY_FIELDS:
        return False
    if value.get("event") != "fuelops_certificate_health_delivery_batch":
        return False
    counts = (
        value.get("observed"),
        value.get("new_confirmations"),
        value.get("new_receipts"),
    )
    if any(type(item) is not int or item < 0 for item in counts):
        return False
    observed, confirmations, receipts = counts
    return observed <= limit and confirmations <= observed and receipts <= observed


class CertificateHealthCycle:
    """Run one bounded inspection-and-delivery pass when called by the host.

    Monitors are caller-owned DurableCertificateHealthMonitor instances.
    The consumer is a caller-owned SyntheticCertificateHealthTransitionConsumer.
    close() prevents new cycles but does not cancel an in-flight synchronous
    cycle or close dependencies owned by the host.
    """

    def __init__(self, monitors, consumer):
        if not isinstance(monitors, (tuple, list)) or len(monitors) > _MAX_MONITORS:
            raise ValueError("certificate_health_cycle_monitors_invalid")
        if any(not callable(getattr(item, "run_once", None)) for item in monitors):
            raise ValueError("certificate_health_cycle_monitor_invalid")
        if len({id(item) for item in monitors}) != len(monitors):
            raise ValueError("certificate_health_cycle_monitor_duplicate")
        if not callable(getattr(consumer, "run_once", None)):
            raise ValueError("certificate_health_cycle_consumer_invalid")
        self._monitors = tuple(monitors)
        self._consumer = consumer
        self._lock = threading.Lock()
        self._running = False
        self._closed = False
        self._runs = 0
        self._failures = 0
        self._last_status = "never_run"

    def _result(self, status, *, checked=0, skipped=0, inspection_failures=0,
                persistence_failures=0, queued_transitions=0,
                delivery_observed=0, delivery_confirmations=0,
                delivery_receipts=0, failure_stage=None):
        return {
            "event": _EVENT,
            "status": status,
            "monitor_count": len(self._monitors),
            "checked": checked,
            "skipped": skipped,
            "inspection_failures": inspection_failures,
            "persistence_failures": persistence_failures,
            "queued_transitions": queued_transitions,
            "delivery_observed": delivery_observed,
            "delivery_confirmations": delivery_confirmations,
            "delivery_receipts": delivery_receipts,
            "failure_stage": failure_stage,
        }

    def run_once(self, *, deadline, delivery_limit=20):
        """Inspect each monitor once, then drain one bounded delivery batch."""
        if not callable(getattr(deadline, "remaining", None)):
            raise ValueError("certificate_health_cycle_deadline_required")
        if (type(delivery_limit) is not int
                or not 1 <= delivery_limit <= _MAX_DELIVERY_LIMIT):
            raise ValueError("certificate_health_cycle_delivery_limit_invalid")
        with self._lock:
            if self._closed:
                return self._result("closed")
            if self._running:
                return self._result("already_running")
            self._running = True

        checked = skipped = inspection_failures = 0
        persistence_failures = queued_transitions = 0
        delivery_observed = delivery_confirmations = delivery_receipts = 0
        stage = "inspection"
        result = None
        try:
            _remaining(deadline)
            for monitor in self._monitors:
                _remaining(deadline)
                observation = monitor.run_once(deadline=deadline)
                if not _valid_monitor_result(observation):
                    result = self._result(
                        "failed", checked=checked, skipped=skipped,
                        inspection_failures=inspection_failures,
                        persistence_failures=persistence_failures,
                        queued_transitions=queued_transitions,
                        failure_stage=stage,
                    )
                    break
                if observation["checked"]:
                    checked += 1
                else:
                    skipped += 1
                inspection_failures += int(observation["inspection_failed"])
                if observation["transition"] == "persistence_failed":
                    persistence_failures += 1
                if observation["persisted"]:
                    queued_transitions += int(observation["queued"])

            if result is None:
                stage = "delivery"
                _remaining(deadline)
                delivery = self._consumer.run_once(
                    deadline=deadline, limit=delivery_limit,
                )
                if not _valid_delivery_result(delivery, delivery_limit):
                    result = self._result(
                        "failed", checked=checked, skipped=skipped,
                        inspection_failures=inspection_failures,
                        persistence_failures=persistence_failures,
                        queued_transitions=queued_transitions,
                        failure_stage=stage,
                    )
                else:
                    delivery_observed = delivery["observed"]
                    delivery_confirmations = delivery["new_confirmations"]
                    delivery_receipts = delivery["new_receipts"]
                    status = (
                        "partial"
                        if inspection_failures or persistence_failures
                        else "completed"
                    )
                    result = self._result(
                        status, checked=checked, skipped=skipped,
                        inspection_failures=inspection_failures,
                        persistence_failures=persistence_failures,
                        queued_transitions=queued_transitions,
                        delivery_observed=delivery_observed,
                        delivery_confirmations=delivery_confirmations,
                        delivery_receipts=delivery_receipts,
                    )
        except Exception:
            result = self._result(
                "failed", checked=checked, skipped=skipped,
                inspection_failures=inspection_failures,
                persistence_failures=persistence_failures,
                queued_transitions=queued_transitions,
                failure_stage=stage,
            )
        finally:
            with self._lock:
                self._running = False
                self._runs += 1
                self._last_status = result["status"]
                if result["status"] != "completed":
                    self._failures += 1
        return result

    def close(self):
        """Reject future cycles; an in-flight call is allowed to finish."""
        with self._lock:
            self._closed = True
            return {"closed": True, "running": self._running}

    def status_snapshot(self):
        """Return aggregate lifecycle counters without monitor handles."""
        with self._lock:
            return {
                "closed": self._closed,
                "running": self._running,
                "runs": self._runs,
                "non_completed_runs": self._failures,
                "last_status": self._last_status,
                "monitor_count": len(self._monitors),
            }



_INVENTORY_EVENT = "fuelops_certificate_monitor_inventory_v1"
_INVENTORY_KINDS = frozenset(("server_tls", "client_ca_bundle", "client_certificate"))
_INVENTORY_MONITOR_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_INVENTORY_CLAIM_FIELDS = frozenset((
    "event", "monitor_id", "inspection_kind", "interval_seconds",
    "retention_days", "config_revision", "generation", "lease_token",
    "lease_expires_at", "next_due_at",
))


def _valid_inventory_claim(value):
    if type(value) is not dict or set(value) != _INVENTORY_CLAIM_FIELDS:
        return False
    token = value.get("lease_token")
    try:
        token_valid = isinstance(token, str) and str(uuid.UUID(token)) == token
    except (ValueError, AttributeError):
        token_valid = False
    return (
        value.get("event") == _INVENTORY_EVENT
        and isinstance(value.get("monitor_id"), str)
        and _INVENTORY_MONITOR_ID.fullmatch(value["monitor_id"]) is not None
        and value.get("inspection_kind") in _INVENTORY_KINDS
        and type(value.get("interval_seconds")) is int
        and 30 <= value["interval_seconds"] <= 86400
        and type(value.get("retention_days")) is int
        and 1 <= value["retention_days"] <= 365
        and type(value.get("config_revision")) is int
        and 1 <= value["config_revision"] <= 1_000_000
        and type(value.get("generation")) is int
        and 1 <= value["generation"] <= 1_000_000_000
        and token_valid
        and value.get("lease_expires_at") is not None
        and value.get("next_due_at") is not None
    )


def _valid_inventory_completion(value, claim, expected_status):
    common = {
        "event": _INVENTORY_EVENT,
        "status": expected_status,
        "monitor_id": claim["monitor_id"],
        "generation": claim["generation"],
    }
    if type(value) is not dict:
        return False
    if expected_status == "lease_lost":
        return set(value) == set(common) and all(
            value.get(key) == expected for key, expected in common.items()
        )
    expected = common | {"next_due_at": value.get("next_due_at"),
                         "retention_days": claim["retention_days"]}
    return (
        set(value) == set(expected)
        and all(value.get(key) == expected_value
                for key, expected_value in expected.items())
        and value.get("next_due_at") is not None
        and type(value.get("retention_days")) is int
    )


class InventoryCertificateHealthCycle:
    """Claim due inventory rows, run trusted monitors, and settle exact leases.

    The host still owns scheduler cadence. monitor_factory must return a fresh
    DurableCertificateHealthMonitor for the supplied opaque handle and fixed
    inspection kind. Lease tokens never leave this coordinator. No thread,
    timer, listener, inspector or provider is started here.
    """

    def __init__(self, inventory, monitor_factory, consumer, *,
                 max_batch=20, lease_seconds=60, retry_after_seconds=60):
        if (not callable(getattr(inventory, "claim_due", None))
                or not callable(getattr(inventory, "complete", None))):
            raise ValueError("certificate_inventory_cycle_inventory_invalid")
        if not callable(monitor_factory):
            raise ValueError("certificate_inventory_cycle_factory_invalid")
        if not callable(getattr(consumer, "run_once", None)):
            raise ValueError("certificate_inventory_cycle_consumer_invalid")
        if type(max_batch) is not int or not 1 <= max_batch <= _MAX_MONITORS:
            raise ValueError("certificate_inventory_cycle_batch_invalid")
        if type(lease_seconds) is not int or not 5 <= lease_seconds <= 600:
            raise ValueError("certificate_inventory_cycle_lease_invalid")
        if (type(retry_after_seconds) is not int
                or not 1 <= retry_after_seconds <= 3600):
            raise ValueError("certificate_inventory_cycle_retry_invalid")
        self._inventory = inventory
        self._monitor_factory = monitor_factory
        self._consumer = consumer
        self._max_batch = max_batch
        self._lease_seconds = lease_seconds
        self._retry_after_seconds = retry_after_seconds
        self._lock = threading.Lock()
        self._running = False
        self._closed = False
        self._runs = 0
        self._non_completed = 0
        self._last_status = "never_run"

    def _result(self, status, *, claimed=0, checked=0, skipped=0,
                monitor_failures=0, inspection_failures=0,
                persistence_failures=0, completed=0, retry_scheduled=0,
                lease_lost=0, delivery_observed=0,
                delivery_confirmations=0, delivery_receipts=0,
                failure_stage=None):
        return {
            "event": "fuelops_inventory_certificate_health_cycle_v1",
            "status": status,
            "claimed": claimed,
            "checked": checked,
            "skipped": skipped,
            "monitor_failures": monitor_failures,
            "inspection_failures": inspection_failures,
            "persistence_failures": persistence_failures,
            "completed": completed,
            "retry_scheduled": retry_scheduled,
            "lease_lost": lease_lost,
            "delivery_observed": delivery_observed,
            "delivery_confirmations": delivery_confirmations,
            "delivery_receipts": delivery_receipts,
            "failure_stage": failure_stage,
        }

    def run_once(self, *, deadline, inventory_limit=None, delivery_limit=20):
        """Run one due-work batch and one delivery batch within one deadline."""
        if not callable(getattr(deadline, "remaining", None)):
            raise ValueError("certificate_inventory_cycle_deadline_required")
        limit = self._max_batch if inventory_limit is None else inventory_limit
        if type(limit) is not int or not 1 <= limit <= self._max_batch:
            raise ValueError("certificate_inventory_cycle_batch_invalid")
        if (type(delivery_limit) is not int
                or not 1 <= delivery_limit <= _MAX_DELIVERY_LIMIT):
            raise ValueError("certificate_inventory_cycle_delivery_limit_invalid")
        with self._lock:
            if self._closed:
                return self._result("closed")
            if self._running:
                return self._result("already_running")
            self._running = True

        claimed = checked = skipped = 0
        monitor_failures = inspection_failures = persistence_failures = 0
        completed = retry_scheduled = lease_lost = 0
        delivery_observed = delivery_confirmations = delivery_receipts = 0
        stage = "inventory_claim"
        result = None
        try:
            _remaining(deadline)
            claims = self._inventory.claim_due(
                deadline=deadline, limit=limit, lease_seconds=self._lease_seconds,
            )
            if type(claims) is not list or len(claims) > limit:
                result = self._result("failed", failure_stage=stage)
            elif any(not _valid_inventory_claim(item) for item in claims):
                # Any claimed but malformed lease is left to expire and be
                # reclaimed; never pass an untrusted token to a monitor.
                result = self._result(
                    "failed", claimed=len(claims), failure_stage=stage,
                )
            elif len({item["monitor_id"] for item in claims}) != len(claims):
                result = self._result(
                    "failed", claimed=len(claims), failure_stage=stage,
                )
            else:
                claimed = len(claims)
                for claim in claims:
                    _remaining(deadline)
                    stage = "inspection"
                    succeeded = False
                    observation = None
                    try:
                        monitor = self._monitor_factory(
                            monitor_id=claim["monitor_id"],
                            inspection_kind=claim["inspection_kind"],
                            interval_seconds=claim["interval_seconds"],
                        )
                        if not callable(getattr(monitor, "run_once", None)):
                            raise ValueError("certificate_inventory_cycle_monitor_invalid")
                        observation = monitor.run_once(deadline=deadline)
                    except Exception:
                        monitor_failures += 1

                    if _valid_monitor_result(observation):
                        if observation["checked"]:
                            checked += 1
                        else:
                            skipped += 1
                        inspection_failures += int(observation["inspection_failed"])
                        if observation["transition"] == "persistence_failed":
                            persistence_failures += 1
                        succeeded = (
                            observation["checked"]
                            and observation["persisted"]
                            and observation["transition"] in _SUCCESS_TRANSITIONS
                        )
                    else:
                        if observation is not None:
                            monitor_failures += 1
                        skipped += int(observation is not None)

                    stage = "inventory_complete"
                    _remaining(deadline)
                    try:
                        completion = self._inventory.complete(
                            claim["monitor_id"], claim["lease_token"],
                            claim["generation"], succeeded=succeeded,
                            deadline=deadline,
                            retry_after_seconds=(
                                None if succeeded else self._retry_after_seconds
                            ),
                        )
                    except Exception:
                        monitor_failures += 1
                        continue

                    expected_status = (
                        "completed" if succeeded else "retry_scheduled"
                    )
                    if _valid_inventory_completion(
                        completion, claim, expected_status,
                    ):
                        if succeeded:
                            completed += 1
                        else:
                            retry_scheduled += 1
                    elif _valid_inventory_completion(
                        completion, claim, "lease_lost",
                    ):
                        lease_lost += 1
                    else:
                        result = self._result(
                            "failed", claimed=claimed, checked=checked,
                            skipped=skipped, monitor_failures=monitor_failures,
                            inspection_failures=inspection_failures,
                            persistence_failures=persistence_failures,
                            completed=completed, retry_scheduled=retry_scheduled,
                            lease_lost=lease_lost, failure_stage=stage,
                        )
                        break

                if result is None:
                    stage = "delivery"
                    _remaining(deadline)
                    delivery = self._consumer.run_once(
                        deadline=deadline, limit=delivery_limit,
                    )
                    if not _valid_delivery_result(delivery, delivery_limit):
                        result = self._result(
                            "failed", claimed=claimed, checked=checked,
                            skipped=skipped, monitor_failures=monitor_failures,
                            inspection_failures=inspection_failures,
                            persistence_failures=persistence_failures,
                            completed=completed, retry_scheduled=retry_scheduled,
                            lease_lost=lease_lost, failure_stage=stage,
                        )
                    else:
                        delivery_observed = delivery["observed"]
                        delivery_confirmations = delivery["new_confirmations"]
                        delivery_receipts = delivery["new_receipts"]
                        partial = any((
                            skipped, monitor_failures, inspection_failures,
                            persistence_failures, retry_scheduled, lease_lost,
                        ))
                        result = self._result(
                            "partial" if partial else "completed",
                            claimed=claimed, checked=checked, skipped=skipped,
                            monitor_failures=monitor_failures,
                            inspection_failures=inspection_failures,
                            persistence_failures=persistence_failures,
                            completed=completed, retry_scheduled=retry_scheduled,
                            lease_lost=lease_lost,
                            delivery_observed=delivery_observed,
                            delivery_confirmations=delivery_confirmations,
                            delivery_receipts=delivery_receipts,
                        )
        except Exception:
            result = self._result(
                "failed", claimed=claimed, checked=checked, skipped=skipped,
                monitor_failures=monitor_failures,
                inspection_failures=inspection_failures,
                persistence_failures=persistence_failures,
                completed=completed, retry_scheduled=retry_scheduled,
                lease_lost=lease_lost, failure_stage=stage,
            )
        finally:
            with self._lock:
                self._running = False
                self._runs += 1
                self._last_status = result["status"]
                if result["status"] != "completed":
                    self._non_completed += 1
        return result

    def close(self):
        """Reject new cycles while allowing an in-flight synchronous cycle to finish."""
        with self._lock:
            self._closed = True
            return {"closed": True, "running": self._running}

    def status_snapshot(self):
        """Return aggregate lifecycle data without monitor handles or lease tokens."""
        with self._lock:
            return {
                "closed": self._closed,
                "running": self._running,
                "runs": self._runs,
                "non_completed_runs": self._non_completed,
                "last_status": self._last_status,
                "max_batch": self._max_batch,
            }
