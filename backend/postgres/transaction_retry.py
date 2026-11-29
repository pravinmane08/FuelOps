"""Bounded transaction waits and retry for the synthetic correction adapter.

Only PostgreSQL transaction-abort SQLSTATEs are retryable. The caller must
supply an idle connection so each attempt owns a top-level transaction.
No connection/transport error is retried: its commit outcome may be ambiguous.
"""
import time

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


def _set_local_timeouts(connection):
    # The third set_config argument makes both settings transaction-local.
    # They are fixed reference bounds, never request-selected configuration.
    connection.execute(TIMEOUT_SQL, (LOCK_TIMEOUT, STATEMENT_TIMEOUT))


def _raise_timeout(exc):
    code = TIMEOUT_SQLSTATES.get(getattr(exc, "sqlstate", None))
    if code is not None:
        raise ApiError(503, code) from None


def run_command_transaction(connection, operation, *, sleep=time.sleep):
    """Run an idempotent command in a fresh, bounded transaction per attempt.

    A serialization failure (40001) or deadlock victim (40P01) aborts the
    entire transaction. Retry only after the context manager has rolled it
    back. The operation must reacquire its lock and recheck replay/lifecycle
    state on every attempt. Lock/statement timeouts fail closed without retry.
    """
    _require_idle(connection)
    for attempt in range(MAX_ATTEMPTS):
        try:
            with connection.transaction():
                _set_local_timeouts(connection)
                return operation()
        except Exception as exc:
            _raise_timeout(exc)
            if getattr(exc, "sqlstate", None) not in RETRYABLE_SQLSTATES:
                raise
            if attempt + 1 == MAX_ATTEMPTS:
                raise ApiError(503, "transaction_retry_exhausted") from None
            sleep(BASE_DELAY_SECONDS * (2 ** attempt))


def run_read_transaction(connection, operation):
    """Run one bounded read transaction; never retry it."""
    _require_idle(connection)
    try:
        with connection.transaction():
            _set_local_timeouts(connection)
            return operation()
    except Exception as exc:
        _raise_timeout(exc)
        raise
