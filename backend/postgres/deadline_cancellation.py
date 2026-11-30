"""Synthetic driver cancellation for deadline-bound SQL, never for commit.

The watchdog exists only while a transaction's statements are running. It is
cancelled and joined before the transaction context can commit or the lease
can be released. A fired watchdog always fails the transaction closed.
"""
from contextlib import contextmanager
import threading

from stock_api import ApiError

CANCEL_TIMEOUT_SECONDS = 1.0


@contextmanager
def cancel_at_deadline(connection, deadline):
    """Request psycopg's thread-safe cancellation at the remaining budget.

    This is not a hard transport/commit deadline: cancel_safe itself is
    bounded, and a failed cancellation cannot interrupt a broken driver.
    Joining the watchdog prevents a late cancellation from reaching a later
    transaction or a reused connection. Never retry a fired watchdog.
    """
    if deadline is None:
        yield
        return
    cancel = getattr(connection, "cancel_safe", None)
    if not callable(cancel):
        raise RuntimeError("correction_connection_cancellation_unsupported")
    fired = threading.Event()

    def expire():
        fired.set()
        try:
            cancel(timeout=CANCEL_TIMEOUT_SECONDS)
        except Exception:
            # Do not leak driver details. The operation may still be blocked;
            # the transaction is failed closed when control returns.
            pass

    timer = threading.Timer(deadline.remaining(), expire)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
        timer.join()
        if fired.is_set():
            raise ApiError(503, "request_deadline_exceeded") from None



@contextmanager
def cancel_commit_at_deadline(connection, deadline):
    """Arm cancellation only after the command body has completed.

    COMMIT is an ambiguity boundary: a fired watchdog cannot prove whether
    the server committed, even if cancellation reports an error or COMMIT
    returns successfully. Join before lease release, discard the connection
    and report an unknown outcome without retry. This is best-effort driver
    cancellation, not a hard transport deadline or proof of rollback.
    """
    if deadline is None:
        yield lambda: None
        return
    cancel = getattr(connection, "cancel_safe", None)
    if not callable(cancel):
        raise RuntimeError("correction_connection_cancellation_unsupported")
    fired = threading.Event()
    timer = None

    def expire():
        fired.set()
        try:
            cancel(timeout=CANCEL_TIMEOUT_SECONDS)
        except Exception:
            # A broken transport may not be interruptible. Never expose the
            # driver error or infer that COMMIT was rolled back.
            pass

    def arm():
        nonlocal timer
        if timer is not None:
            raise RuntimeError("commit_watchdog_already_armed")
        timer = threading.Timer(deadline.remaining(), expire)
        timer.daemon = True
        timer.start()

    try:
        yield arm
    finally:
        if timer is not None:
            timer.cancel()
            timer.join()
        if fired.is_set():
            # Never return a possibly committed connection to a pool. The
            # caller may only observe/replay the original key on a fresh lease.
            try:
                connection.close()
            except Exception:
                pass
            raise ApiError(503, "commit_outcome_unknown") from None
