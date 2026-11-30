"""Bounded transaction waits and retry for the synthetic correction adapter.

Only PostgreSQL transaction-abort SQLSTATEs are retryable. The caller must
supply an idle connection so each attempt owns a top-level transaction.
No connection/transport error is retried. A lost commit acknowledgement is
reported as an unknown outcome and the connection is discarded; only an
explicit same-key replay on a fresh connection may resolve it.
"""
import time

from postgres.deadline_cancellation import cancel_at_deadline, cancel_commit_at_deadline
from stock_api import ApiError

RETRYABLE_SQLSTATES = frozenset(("40001", "40P01"))
TIMEOUT_SQLSTATES = {
    "55P03": "transaction_lock_timeout",
    "57014": "transaction_statement_timeout",
}
MAX_ATTEMPTS = 3
BASE_DELAY_SECONDS = 0.01
LOCK_TIMEOUT = "1000ms"
STATEMENT_TIMEOUT = "5000ms"
TIMEOUT_SQL = (
    "SELECT set_config('lock_timeout', %s, true), "
    "set_config('statement_timeout', %s, true)"
)


def _require_idle(connection):
    if getattr(connection.info.transaction_status, "name", None) != "IDLE":
        raise RuntimeError("correction_connection_not_idle")


def _check_deadline(deadline):
    if deadline is not None:
        deadline.remaining()


def _set_local_timeouts(connection, deadline):
    # Transaction-local settings can only be tightened by the trusted budget.
    if deadline is None:
        settings = (LOCK_TIMEOUT, STATEMENT_TIMEOUT)
    else:
        settings = (
            f"{deadline.milliseconds(1000)}ms",
            f"{deadline.milliseconds(5000)}ms",
        )
    connection.execute(TIMEOUT_SQL, settings)


def _raise_timeout(exc):
    code = TIMEOUT_SQLSTATES.get(getattr(exc, "sqlstate", None))
    if code is not None:
        raise ApiError(503, code) from None


def _commit_outcome_unknown(connection, exc):
    """Classify only transport loss while exiting a completed command body.

    A PostgreSQL connection exception (SQLSTATE class 08), or a driver error
    that leaves the connection broken/closed/UNKNOWN, cannot prove whether
    COMMIT reached the server. Other commit errors retain their own policy.
    """
    state = getattr(exc, "sqlstate", None)
    if isinstance(state, str):
        return state.startswith("08")
    info = getattr(connection, "info", None)
    status = getattr(getattr(info, "transaction_status", None), "name", None)
    return (bool(getattr(connection, "closed", False)) or
            bool(getattr(connection, "broken", False)) or status == "UNKNOWN")


def _discard_ambiguous_connection(connection):
    # Never return a possibly committed/broken session to a lease provider.
    # Closing is best effort; a real psycopg connection becomes closed/broken.
    try:
        connection.close()
    except Exception:
        pass


def run_command_transaction(connection, operation, *, sleep=time.sleep, deadline=None):
    """Run an idempotent command in a fresh, bounded transaction per attempt.

    A serialization failure (40001) or deadlock victim (40P01) aborts the
    entire transaction. Retry only after the context manager has rolled it
    back. The operation must reacquire its lock and recheck replay/lifecycle
    state on every attempt. Lock/statement timeouts fail closed without retry.
    """
    _require_idle(connection)
    for attempt in range(MAX_ATTEMPTS):
        commit_pending = False
        try:
            _check_deadline(deadline)
            # The statement watchdog is joined before COMMIT. A separate
            # watchdog is armed only for transaction exit; if it fires, even
            # a successful return cannot establish the commit outcome.
            with cancel_commit_at_deadline(connection, deadline) as arm_commit:
                with connection.transaction():
                    with cancel_at_deadline(connection, deadline):
                        _set_local_timeouts(connection, deadline)
                        _check_deadline(deadline)
                        result = operation()
                        _check_deadline(deadline)
                    commit_pending = True
                    arm_commit()
            return result
        except Exception as exc:
            _raise_timeout(exc)
            if (commit_pending and
                    _commit_outcome_unknown(connection, exc)):
                _discard_ambiguous_connection(connection)
                raise ApiError(503, "commit_outcome_unknown") from None
            if getattr(exc, "sqlstate", None) not in RETRYABLE_SQLSTATES:
                raise
            if attempt + 1 == MAX_ATTEMPTS:
                raise ApiError(503, "transaction_retry_exhausted") from None
            delay = BASE_DELAY_SECONDS * (2 ** attempt)
            if deadline is not None and deadline.remaining() <= delay:
                raise ApiError(503, "request_deadline_exceeded") from None
            sleep(delay)
            _check_deadline(deadline)


def run_read_transaction(connection, operation, *, deadline=None):
    """Run one bounded read transaction; never retry it."""
    _require_idle(connection)
    try:
        _check_deadline(deadline)
        with connection.transaction():
            with cancel_at_deadline(connection, deadline):
                _set_local_timeouts(connection, deadline)
                _check_deadline(deadline)
                result = operation()
                _check_deadline(deadline)
            return result
    except Exception as exc:
        _raise_timeout(exc)
        raise
