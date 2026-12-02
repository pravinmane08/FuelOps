"""Explicit, bounded certificate-health transition monitoring.

The caller owns scheduling and delivery. This module starts no thread, opens
no network connection, persists no certificate material and emits only
low-cardinality state transitions.
"""
from collections.abc import Mapping
import hashlib
import math
import re
import threading
import time


_MONITOR_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_HEALTHY = frozenset(("healthy", "valid", "good"))
_WARNING = frozenset(("expiring_soon", "crl_expiring_soon", "ocsp_expiring_soon"))
_CONFIRMATIONS = frozenset(("accepted", "duplicate"))
_MIN_INTERVAL_SECONDS = 30.0
_MAX_INTERVAL_SECONDS = 24 * 60 * 60.0


def _interval(value):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not _MIN_INTERVAL_SECONDS <= value <= _MAX_INTERVAL_SECONDS):
        raise ValueError("certificate_monitor_interval_invalid")
    return float(value)


def _clock_value(clock):
    try:
        value = clock()
    except Exception:
        return None
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value)):
        return None
    return float(value)


def _normalized_state(snapshot):
    if isinstance(snapshot, Mapping):
        status = snapshot.get("status")
    else:
        status = getattr(snapshot, "status", None)
    if not isinstance(status, str) or not status or len(status) > 64:
        return "unhealthy"
    if status in _HEALTHY:
        return "healthy"
    if status in _WARNING:
        return "warning"
    # Unknown, revoked, stale, malformed and policy-failure statuses all fail
    # closed into one low-cardinality state; the raw status is never emitted.
    return "unhealthy"


class CertificateHealthMonitor:
    """Rate-limit explicit inspections and emit only confirmed state changes.

    The monitor is process-local. A caller invokes run_once() from its own
    scheduler. The injected inspector returns an existing certificate-health
    snapshot; the injected sink must return "accepted" or "duplicate".
    """

    def __init__(self, monitor_id, inspect, emit, *, interval_seconds=300,
                 clock=time.monotonic):
        if not isinstance(monitor_id, str) or not _MONITOR_ID.fullmatch(monitor_id):
            raise ValueError("certificate_monitor_id_invalid")
        if not callable(inspect) or not callable(emit) or not callable(clock):
            raise ValueError("certificate_monitor_callbacks_required")
        self._monitor_id = monitor_id
        self._inspect = inspect
        self._emit = emit
        self._interval = _interval(interval_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._running = False
        self._last_clock = None
        self._last_attempt = None
        self._state = None
        self._sequence = 0
        self._checks = 0

    def _result(self, *, checked, state, transition, inspection_failed=False):
        return {
            "event": "certificate_health_monitor_run",
            "checked": checked,
            "state": state if state is not None else "unknown",
            "transition": transition,
            "inspection_failed": inspection_failed,
        }

    def _transition_event(self, state, transition, sequence):
        material = "\0".join((
            "fuelops-certificate-health-v1",
            self._monitor_id,
            str(sequence),
            transition,
            state,
        ))
        digest = hashlib.sha256(material.encode("ascii")).hexdigest()
        return {
            "event": "fuelops_certificate_health_transition_v1",
            "monitor": self._monitor_id,
            "transition": transition,
            "state": state,
            "sequence": sequence,
            "idempotency_key": "fuelops-cert-health-v1-" + digest,
        }

    def run_once(self):
        """Perform at most one due inspection; never starts or sleeps a loop."""
        with self._lock:
            if self._running:
                return self._result(
                    checked=False, state=self._state,
                    transition="already_running",
                )
            now = _clock_value(self._clock)
            if now is None or (
                self._last_clock is not None and now < self._last_clock
            ):
                return self._result(
                    checked=False, state=self._state,
                    transition="clock_invalid",
                )
            self._last_clock = now
            if (self._last_attempt is not None
                    and now - self._last_attempt < self._interval):
                return self._result(
                    checked=False, state=self._state,
                    transition="not_due",
                )
            self._last_attempt = now
            self._running = True
            previous = self._state

        try:
            inspection_failed = False
            try:
                current = _normalized_state(self._inspect())
            except Exception:
                current = "unhealthy"
                inspection_failed = True

            if current == previous:
                transition = "unchanged"
                event = None
                sequence = self._sequence
            elif current == "healthy" and previous is not None:
                transition = "recovered"
                sequence = self._sequence + 1
                event = self._transition_event(current, transition, sequence)
            elif current == "healthy":
                # An initially healthy certificate does not page.
                transition = "unchanged"
                sequence = self._sequence
                event = None
            else:
                transition = "alert"
                sequence = self._sequence + 1
                event = self._transition_event(current, transition, sequence)

            if event is not None:
                try:
                    confirmation = self._emit(dict(event))
                except Exception:
                    confirmation = None
                if confirmation not in _CONFIRMATIONS:
                    with self._lock:
                        self._checks += 1
                    return self._result(
                        checked=True,
                        state=previous,
                        transition="delivery_failed",
                        inspection_failed=inspection_failed,
                    )

            with self._lock:
                self._state = current
                self._sequence = sequence
                self._checks += 1
            return self._result(
                checked=True,
                state=current,
                transition=transition,
                inspection_failed=inspection_failed,
            )
        finally:
            with self._lock:
                self._running = False

    def status_snapshot(self):
        """Return counters and normalized state without the opaque monitor ID."""
        with self._lock:
            state = self._state
            checks = self._checks
            sequence = self._sequence
            last_attempt = self._last_attempt
            running = self._running
        now = _clock_value(self._clock)
        if now is None or last_attempt is None or now < last_attempt:
            next_check = None
        else:
            next_check = max(0, math.ceil(
                self._interval - (now - last_attempt),
            ))
        return {
            "state": state if state is not None else "unknown",
            "checks": checks,
            "confirmed_transitions": sequence,
            "running": running,
            "next_check_in_seconds": next_check,
        }


class DurableCertificateHealthMonitor:
    """Caller-scheduled monitor backed by a durable PostgreSQL transition outbox.

    Unlike CertificateHealthMonitor, this adapter submits every normalized
    observation to the outbox. The database decides whether it is a transition,
    so a fresh process can detect recovery from a previously unhealthy state.
    It starts no thread and performs no external delivery.
    """

    def __init__(self, monitor_id, inspect, outbox, *, interval_seconds=300,
                 clock=time.monotonic):
        if not isinstance(monitor_id, str) or not _MONITOR_ID.fullmatch(monitor_id):
            raise ValueError("certificate_monitor_id_invalid")
        if (not callable(inspect)
                or not callable(getattr(outbox, "observe_state", None))
                or not callable(clock)):
            raise ValueError("certificate_monitor_callbacks_required")
        self._monitor_id = monitor_id
        self._inspect = inspect
        self._outbox = outbox
        self._interval = _interval(interval_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._running = False
        self._last_clock = None
        self._last_attempt = None
        self._state = None
        self._checks = 0
        self._persisted_transitions = 0

    def run_once(self, *, deadline):
        """Inspect once and persist the normalized state within the caller's budget."""
        if not callable(getattr(deadline, "remaining", None)):
            raise ValueError("certificate_health_deadline_required")
        deadline.remaining()
        with self._lock:
            if self._running:
                return {
                    "checked": False, "state": self._state or "unknown",
                    "transition": "already_running", "persisted": False,
                    "inspection_failed": False,
                }
            now = _clock_value(self._clock)
            if now is None or (
                self._last_clock is not None and now < self._last_clock
            ):
                return {
                    "checked": False, "state": self._state or "unknown",
                    "transition": "clock_invalid", "persisted": False,
                    "inspection_failed": False,
                }
            self._last_clock = now
            if (self._last_attempt is not None
                    and now - self._last_attempt < self._interval):
                return {
                    "checked": False, "state": self._state or "unknown",
                    "transition": "not_due", "persisted": False,
                    "inspection_failed": False,
                }
            self._last_attempt = now
            self._running = True

        try:
            inspection_failed = False
            try:
                current = _normalized_state(self._inspect())
            except Exception:
                current = "unhealthy"
                inspection_failed = True

            try:
                persisted = self._outbox.observe_state(
                    self._monitor_id, current, deadline=deadline,
                )
            except Exception:
                with self._lock:
                    self._checks += 1
                    previous = self._state
                return {
                    "checked": True, "state": previous or "unknown",
                    "transition": "persistence_failed", "persisted": False,
                    "inspection_failed": inspection_failed,
                }

            expected_fields = {
                "event", "monitor", "state", "transition", "sequence",
                "queued", "idempotency_key",
            }
            valid = (
                type(persisted) is dict
                and set(persisted) == expected_fields
                and persisted.get("event") == "fuelops_certificate_health_transition_v1"
                and persisted.get("monitor") == self._monitor_id
                and persisted.get("state") == current
                and persisted.get("transition") in {"unchanged", "alert", "recovered"}
                and type(persisted.get("sequence")) is int
                and persisted["sequence"] >= 0
                and type(persisted.get("queued")) is bool
                and persisted["queued"] == (persisted["transition"] in {"alert", "recovered"})
                and (
                    persisted.get("idempotency_key") is None
                    if not persisted["queued"]
                    else isinstance(persisted.get("idempotency_key"), str)
                    and persisted["idempotency_key"].startswith("fuelops-cert-health-v1-")
                )
            )
            if not valid:
                with self._lock:
                    self._checks += 1
                    previous = self._state
                return {
                    "checked": True, "state": previous or "unknown",
                    "transition": "persistence_failed", "persisted": False,
                    "inspection_failed": inspection_failed,
                }

            with self._lock:
                self._state = current
                self._checks += 1
                self._persisted_transitions += int(persisted["queued"])
            return {
                "checked": True,
                "state": current,
                "transition": persisted["transition"],
                "persisted": True,
                "queued": persisted["queued"],
                "inspection_failed": inspection_failed,
            }
        finally:
            with self._lock:
                self._running = False

    def status_snapshot(self):
        """Return bounded process-local counters without the monitor handle."""
        with self._lock:
            state = self._state
            checks = self._checks
            transitions = self._persisted_transitions
            last_attempt = self._last_attempt
            running = self._running
        now = _clock_value(self._clock)
        if now is None or last_attempt is None or now < last_attempt:
            next_check = None
        else:
            next_check = max(0, math.ceil(
                self._interval - (now - last_attempt),
            ))
        return {
            "state": state if state is not None else "unknown",
            "checks": checks,
            "persisted_transitions": transitions,
            "running": running,
            "next_check_in_seconds": next_check,
        }
