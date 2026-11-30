"""Deadline-aware connection establishment for the disposable synthetic database.

This factory is deliberately narrower than a production connector. It accepts
only a loopback fuelops_test URL and a fixed isolated schema. No request data
can select a DSN, schema, timeout, or libpq option. The caller still owns
pooling and disposal; this is not a production connection/cancellation layer.
"""
import re
from urllib.parse import urlsplit

from stock_api import ApiError


class SyntheticPostgresConnect:
    """Open one idle connection with a bounded libpq connect timeout.

    libpq's connect_timeout is an integer number of seconds and values below
    two seconds are raised to two by libpq. Never round a smaller request
    budget up: refuse a new connection instead. The pool checks the same
    deadline again after the factory returns and discards a late connection.
    """

    def __init__(self, dsn, schema, *, connect_timeout=2, connector=None):
        try:
            parsed = urlsplit(dsn)
            port = parsed.port
        except (TypeError, ValueError):
            raise ValueError("invalid synthetic PostgreSQL DSN") from None
        if (parsed.scheme not in ("postgres", "postgresql") or
                parsed.hostname not in ("localhost", "127.0.0.1") or
                parsed.username != "fuelops_test" or not parsed.password or
                parsed.path != "/fuelops_test" or parsed.query or parsed.fragment or
                (port is not None and not 1 <= port <= 65535)):
            raise ValueError("synthetic connection requires loopback fuelops_test")
        if (not isinstance(schema, str) or
                re.fullmatch(r"fuelops_[a-z0-9_]{1,55}", schema) is None):
            raise ValueError("invalid synthetic schema")
        if (isinstance(connect_timeout, bool) or not isinstance(connect_timeout, int)
                or not 2 <= connect_timeout <= 30):
            raise ValueError("connect_timeout must be between 2 and 30 seconds")
        if connector is not None and not callable(connector):
            raise ValueError("connector must be callable")
        self._dsn = dsn
        self._schema = schema
        self._timeout = connect_timeout
        self._connector = connector

    def __call__(self, *, deadline=None):
        timeout = self._timeout
        if deadline is not None:
            # Do not let libpq silently raise a sub-two-second budget.
            timeout = min(timeout, int(deadline.remaining()))
            if timeout < 2:
                raise ApiError(503, "request_deadline_exceeded")
        connector = self._connector
        if connector is None:
            # The driver is installed only in the synthetic PostgreSQL job.
            import psycopg
            connector = psycopg.connect
        return connector(
            self._dsn, connect_timeout=timeout,
            options=f"-c search_path={self._schema}",
        )
