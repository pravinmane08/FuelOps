"""Bounded whole-transaction retry helper for the synthetic PostgreSQL reference.

The caller supplies a fresh-connection factory and a transaction callback. Each
attempt runs in the connection context manager so an exception exits the whole
transaction before any retry. Ambiguous commits are deliberately not replayed:
the caller must resolve them by looking up the original idempotency key.
"""
from __future__ import annotations

import random
import time
from collections.abc import Callable
from typing import TypeVar

T = TypeVar("T")
RETRYABLE_SQLSTATES = frozenset({"40P01", "40001"})
MAX_ATTEMPTS = 3


def _sqlstate(error: BaseException) -> str | None:
    """Read SQLSTATE from psycopg-style errors without importing a driver."""
    value = getattr(error, "sqlstate", None)
    if value is None:
        value = getattr(getattr(error, "diag", None), "sqlstate", None)
    return value if isinstance(value, str) else None


def run_transaction(
    connect: Callable[[], object],
    operation: Callable[[object], T],
    *,
    timeout_seconds: float,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    random_uniform: Callable[[float, float], float] = random.uniform,
) -> T:
    """Run an operation with at most 3 fresh-connection transaction attempts.

    Only SQLSTATE 40P01 and 40001 are retried. Backoff uses full jitter with
    25ms and 50ms caps. timeout_seconds bounds callback execution and retry
    scheduling; configure a driver/server statement timeout as well to bound
    blocking database calls and commit I/O.
    The operation must reuse the same scoped idempotency key and payload across
    invocations; this helper never creates or changes either.
    """
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
        raise ValueError("timeout_seconds must be a positive finite number")
    if timeout_seconds <= 0 or timeout_seconds == float("inf") or timeout_seconds != timeout_seconds:
        raise ValueError("timeout_seconds must be a positive finite number")

    deadline = monotonic() + float(timeout_seconds)
    last_error: BaseException | None = None

    for attempt in range(1, MAX_ATTEMPTS + 1):
        if monotonic() >= deadline:
            if last_error is not None:
                raise last_error
            raise TimeoutError("transaction retry deadline expired")

        connection = connect()
        try:
            # Check inside the transaction context: a callback that finishes
            # after the deadline raises here, forcing the context to roll back
            # rather than committing a late successful result.
            with connection:
                result = operation(connection)
                if monotonic() >= deadline:
                    raise TimeoutError("transaction retry deadline expired")
                return result
        except Exception as error:
            last_error = error
            if _sqlstate(error) not in RETRYABLE_SQLSTATES or attempt == MAX_ATTEMPTS:
                raise
        finally:
            close = getattr(connection, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass

        cap = 0.025 if attempt == 1 else 0.050
        remaining = deadline - monotonic()
        if remaining <= 0:
            assert last_error is not None
            raise last_error
        delay = random_uniform(0.0, cap)
        if not isinstance(delay, (int, float)) or delay < 0 or delay > cap:
            raise ValueError("random_uniform returned a value outside its bounds")
        if delay >= remaining:
            assert last_error is not None
            raise last_error
        if delay:
            sleep(delay)

    assert last_error is not None
    raise last_error
