"""Bounded retry for the synthetic PostgreSQL correction command.

Only PostgreSQL transaction-abort SQLSTATEs are retryable. The caller must
supply an idle connection so each attempt owns a top-level transaction.
No connection/transport error is retried: its commit outcome may be ambiguous.
"""
import time

from stock_api import ApiError

RETRYABLE_SQLSTATES = frozenset(("40001", "40P01"))
MAX_ATTEMPTS = 3
BASE_DELAY_SECONDS = 0.01


def run_command_transaction(connection, operation, *, sleep=time.sleep):
    """Run an idempotent command in a fresh transaction, at most three times.

    A serialization failure (40001) or deadlock victim (40P01) aborts the
    entire transaction. Retry only after the context manager has rolled it
    back. The operation must reacquire its lock and recheck replay/lifecycle
    state on every attempt. Other errors are never retried.
    """
    if getattr(connection.info.transaction_status, "name", None) != "IDLE":
        raise RuntimeError("correction_connection_not_idle")
    for attempt in range(MAX_ATTEMPTS):
        try:
            with connection.transaction():
                return operation()
        except Exception as exc:
            if getattr(exc, "sqlstate", None) not in RETRYABLE_SQLSTATES:
                raise
            if attempt + 1 == MAX_ATTEMPTS:
                raise ApiError(503, "transaction_retry_exhausted") from None
            sleep(BASE_DELAY_SECONDS * (2 ** attempt))
