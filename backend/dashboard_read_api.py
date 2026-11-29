"""Authenticated, station/product-scoped dashboard read reference.

Compose outside VerifiedIdentityMiddleware and inside RequestTelemetry. The
caller supplies no tenant or actor: authorization comes only from the verified
principal. This adapter is read-only and uses the existing SQLite facts.
"""
import re
from urllib.parse import parse_qsl

from lifecycle_api import LifecycleStore
from shift_api import ShiftStore, application as shift_application
from stock_api import ApiError, authorize, identifier, json_response

MAX_CURSOR = 9223372036854775807
DEFAULT_LIMIT = 25
MAX_LIMIT = 100
_DECIMAL = re.compile(r"^(?:0|[1-9][0-9]{0,18})$")


def _number(value, field, minimum, maximum):
    if not isinstance(value, str) or not _DECIMAL.fullmatch(value):
        raise ApiError(400, "invalid_" + field)
    number = int(value)
    if not minimum <= number <= maximum:
        raise ApiError(400, "invalid_" + field)
    return number


def page_query(raw):
    """Parse a bounded, strict query. No caller-controlled tenant is accepted."""
    if not isinstance(raw, str) or len(raw) > 512:
        raise ApiError(400, "invalid_query")
    try:
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True,
                          max_num_fields=3)
    except ValueError as exc:
        raise ApiError(400, "invalid_query") from exc
    values = dict(pairs)
    if (len(values) != len(pairs) or not set(values) <= {"product", "after", "limit"}
            or "product" not in values):
        raise ApiError(400, "invalid_query")
    product = identifier(values["product"], "product")
    after = _number(values.get("after", "0"), "cursor", 0, MAX_CURSOR)
    limit = _number(values.get("limit", str(DEFAULT_LIMIT)), "limit", 1, MAX_LIMIT)
    return product, after, limit


class DashboardReadStore:
    """Keyset pages over append-only facts, scoped before pagination."""

    def __init__(self, stock_store):
        self.db = stock_store.db
        # Lifecycle triggers reference shift_close; create that schema first.
        self.shifts = ShiftStore(stock_store)
        self.lifecycle = LifecycleStore(stock_store)
        self.stock = stock_store

    @staticmethod
    def _page(tenant, station, product, rows, limit, project):
        visible = rows[:limit]
        return {
            "tenant": tenant, "station": station, "product": product,
            "limit": limit,
            "items": [project(row) for row in visible],
            "next_cursor": visible[-1]["id"] if len(rows) > limit else None,
        }

    def movements(self, tenant, station, product, after, limit):
        rows = self.db.execute(
            """SELECT * FROM stock_movement
               WHERE tenant=? AND station=? AND product=? AND id>?
               ORDER BY id LIMIT ?""",
            (tenant, station, product, after, limit + 1),
        ).fetchall()
        return self._page(tenant, station, product, rows, limit, self.stock._result)

    def shift_page(self, tenant, station, product, after, limit):
        # A read transaction keeps the open/close/approval facts in one snapshot.
        self.db.execute("BEGIN")
        try:
            rows = self.db.execute(
                """SELECT * FROM shift_open
                   WHERE tenant=? AND station=? AND product=? AND id>?
                   ORDER BY id LIMIT ?""",
                (tenant, station, product, after, limit + 1),
            ).fetchall()

            def project(row):
                lifecycle = self.lifecycle.get(tenant, station, row["shift_id"])
                close = (self.shifts.get(tenant, station, row["shift_id"])
                         if lifecycle["close_id"] is not None else None)
                return {
                    "shift_id": lifecycle["shift_id"], "state": lifecycle["state"],
                    "open": lifecycle["open"], "close": close,
                    "approval": lifecycle["approval"],
                }

            result = self._page(tenant, station, product, rows, limit, project)
            self.db.execute("COMMIT")
            return result
        except BaseException:
            self.db.execute("ROLLBACK")
            raise


def application(stock_store):
    """Add read pages without changing existing stock/shift command routes."""
    reads = DashboardReadStore(stock_store)
    existing = shift_application(stock_store)

    def app(environ, start_response):
        parts = environ.get("PATH_INFO", "").strip("/").split("/")
        if (len(parts) != 4 or parts[:2] != ["v1", "stations"]
                or parts[3] not in ("movements", "shifts")):
            return existing(environ, start_response)
        method = environ.get("REQUEST_METHOD", "")
        # Preserve POST /movements and existing command dispatch.
        if parts[3] == "movements" and method == "POST":
            return existing(environ, start_response)
        try:
            station = identifier(parts[2], "station")
            principal = environ.get("fuelops.principal")
            if method != "GET":
                raise ApiError(405, "method_not_allowed")
            authorize(principal, station, "stock:read")
            product, after, limit = page_query(environ.get("QUERY_STRING", ""))
            if parts[3] == "movements":
                result = reads.movements(principal.tenant, station, product, after, limit)
            else:
                result = reads.shift_page(principal.tenant, station, product, after, limit)
            return json_response(start_response, "200 OK", result)
        except ApiError as exc:
            statuses = {400: "400 Bad Request", 401: "401 Unauthorized",
                        403: "403 Forbidden", 405: "405 Method Not Allowed"}
            return json_response(start_response, statuses[exc.status], {"error": exc.code})

    return app
