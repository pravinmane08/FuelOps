"""Caller-owned orchestration for bounded certificate-health monitoring cycles.

The host owns scheduler cadence and resource lifecycle. This module performs
one synchronous cycle, starts no thread or timer, and opens no network socket.
"""
import math
import threading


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
