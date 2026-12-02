"""Read-only, authenticated PostgreSQL dashboard pages for synthetic ledger facts.

The caller owns an idle psycopg connection and a trusted search_path. Apply
checksum-pinned migrations before constructing the application. This module
never opens a connection, accepts caller-selected tenant scope, or writes facts.
"""
from dashboard_read_api import page_query
from postgres.transaction_retry import run_read_transaction
from shift_api import rupees
from stock_api import ApiError, authorize, identifier, json_response, litres


MOVEMENT_PAGE_SQL = """
SELECT id, tenant, station, product, kind, quantity_milli, reference, actor
  FROM fuelops_stock_movement
 WHERE tenant = %s AND station = %s AND product = %s AND id > %s
 ORDER BY id
 LIMIT %s
"""

# One statement gives each page a single READ COMMITTED snapshot across open,
# close and approval facts. The unique composite keys prevent join fan-out.
SHIFT_PAGE_SQL = """
SELECT o.id, o.tenant, o.station, o.shift_id, o.product,
       o.opening_milli, o.actor AS open_actor,
       c.closing_milli, c.rate_paise, c.collected_paise,
       c.ledger_dispensed_milli, c.expected_paise, c.actor AS close_actor,
       a.actor AS approval_actor
  FROM fuelops_shift_open AS o
  LEFT JOIN fuelops_shift_close AS c
    ON c.tenant = o.tenant AND c.station = o.station AND c.shift_id = o.shift_id
  LEFT JOIN fuelops_shift_approval AS a
    ON a.tenant = o.tenant AND a.station = o.station AND a.shift_id = o.shift_id
 WHERE o.tenant = %s AND o.station = %s AND o.product = %s AND o.id > %s
 ORDER BY o.id
 LIMIT %s
"""


def _page(tenant, station, product, rows, limit, project):
    visible = rows[:limit]
    return {
        "tenant": tenant,
        "station": station,
        "product": product,
        "limit": limit,
        "items": [project(row) for row in visible],
        "next_cursor": visible[-1][0] if len(rows) > limit else None,
    }


def _movement(row):
    fact_id, tenant, station, product, kind, quantity, reference, actor = row
    return {
        "id": fact_id,
        "tenant": tenant,
        "station": station,
        "product": product,
        "kind": kind,
        "quantity_litres": litres(quantity),
        "reference": reference,
        "actor": actor,
    }


def _shift(row):
    (open_id, tenant, station, shift_id, product, opening_milli, open_actor,
     closing_milli, rate_paise, collected_paise, ledger_milli, expected_paise,
     close_actor, approval_actor) = row

    opened = {
        "id": open_id,
        "tenant": tenant,
        "station": station,
        "shift_id": shift_id,
        "product": product,
        "opening_meter_litres": litres(opening_milli),
        "actor": open_actor,
    }
    closed = None
    if closing_milli is not None:
        volume = closing_milli - opening_milli
        closed = {
            "tenant": tenant,
            "station": station,
            "shift_id": shift_id,
            "product": product,
            "opening_meter_litres": litres(opening_milli),
            "closing_meter_litres": litres(closing_milli),
            "meter_volume_litres": litres(volume),
            "ledger_dispensed_litres": litres(ledger_milli),
            "volume_variance_litres": litres(volume - ledger_milli),
            "rate_rupees_per_litre": rupees(rate_paise),
            "expected_rupees": rupees(expected_paise),
            "collected_rupees": rupees(collected_paise),
            "cash_variance_rupees": rupees(collected_paise - expected_paise),
            "actor": close_actor,
        }
    approval = None if approval_actor is None else {
        "tenant": tenant,
        "station": station,
        "shift_id": shift_id,
        "actor": approval_actor,
    }
    return {
        "shift_id": shift_id,
        "state": "APPROVED" if approval else "CLOSED" if closed else "OPEN",
        "open": opened,
        "close": closed,
        "approval": approval,
    }


class PostgresDashboardReadStore:
    """Bounded keyset reads; every call owns one short read transaction."""

    def __init__(self, connection, *, deadline=None):
        self.db = connection
        self.deadline = deadline

    def movements(self, tenant, station, product, after, limit):
        rows = run_read_transaction(
            self.db,
            lambda: self.db.execute(
                MOVEMENT_PAGE_SQL,
                (tenant, station, product, after, limit + 1),
            ).fetchall(),
            deadline=self.deadline,
        )
        return _page(tenant, station, product, rows, limit, _movement)

    def shift_page(self, tenant, station, product, after, limit):
        rows = run_read_transaction(
            self.db,
            lambda: self.db.execute(
                SHIFT_PAGE_SQL,
                (tenant, station, product, after, limit + 1),
            ).fetchall(),
            deadline=self.deadline,
        )
        return _page(tenant, station, product, rows, limit, _shift)


def application(connection, *, deadline=None):
    """WSGI read adapter; the verified identity middleware supplies the principal."""
    reads = PostgresDashboardReadStore(connection, deadline=deadline)

    def app(environ, start_response):
        parts = environ.get("PATH_INFO", "").strip("/").split("/")
        if (len(parts) != 4 or parts[:2] != ["v1", "stations"]
                or parts[3] not in ("movements", "shifts")):
            return json_response(start_response, "404 Not Found", {"error": "not_found"})
        try:
            station = identifier(parts[2], "station")
            if environ.get("REQUEST_METHOD", "") != "GET":
                raise ApiError(405, "method_not_allowed")
            principal = environ.get("fuelops.principal")
            authorize(principal, station, "stock:read")
            product, after, limit = page_query(environ.get("QUERY_STRING", ""))
            if parts[3] == "movements":
                result = reads.movements(
                    principal.tenant, station, product, after, limit,
                )
            else:
                result = reads.shift_page(
                    principal.tenant, station, product, after, limit,
                )
            return json_response(start_response, "200 OK", result)
        except ApiError as exc:
            statuses = {
                400: "400 Bad Request",
                401: "401 Unauthorized",
                403: "403 Forbidden",
                405: "405 Method Not Allowed",
                503: "503 Service Unavailable",
            }
            return json_response(
                start_response,
                statuses.get(exc.status, "500 Internal Server Error"),
                {"error": exc.code},
            )

    return app
