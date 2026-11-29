"""Synthetic PostgreSQL read-only dashboard adapter.

The caller owns the connection, selects an isolated schema and establishes a
verified principal before this WSGI boundary. No command or migration is
performed here. Use a least-privilege read role for integration testing.
"""
from datetime import timezone

from dashboard_read_api import page_query
from shift_api import rupees
from stock_api import ApiError, authorize, identifier, json_response, litres

MOVEMENT_PAGE_SQL = """
    SELECT id, tenant, station, product, kind, quantity_milli, reference,
           actor, created_at
      FROM fuelops_stock_movement
     WHERE tenant = %s AND station = %s AND product = %s AND id > %s
     ORDER BY id LIMIT %s
"""
BALANCE_SQL = """
    SELECT COALESCE(SUM(CASE kind WHEN 'RECEIPT' THEN quantity_milli
                                  ELSE -quantity_milli END), 0)
      FROM fuelops_stock_movement
     WHERE tenant = %s AND station = %s AND product = %s
"""
# One statement gives the open/close/approval facts a single PostgreSQL
# statement snapshot. Scope is applied before keyset pagination.
SHIFT_PAGE_SQL = """
    SELECT o.id AS open_id, o.tenant, o.station, o.shift_id, o.product,
           o.opening_milli AS open_milli, o.actor AS open_actor,
           o.created_at AS open_created_at,
           c.id AS close_id, c.opening_milli AS close_opening_milli,
           c.closing_milli, c.rate_paise, c.collected_paise,
           c.ledger_dispensed_milli, c.expected_paise,
           c.actor AS close_actor, c.created_at AS close_created_at,
           a.id AS approval_id, a.actor AS approval_actor,
           a.created_at AS approval_created_at
      FROM fuelops_shift_open o
      LEFT JOIN fuelops_shift_close c
        ON c.tenant = o.tenant AND c.station = o.station
       AND c.shift_id = o.shift_id AND c.product = o.product
      LEFT JOIN fuelops_shift_approval a
        ON a.tenant = c.tenant AND a.station = c.station
       AND a.shift_id = c.shift_id
     WHERE o.tenant = %s AND o.station = %s AND o.product = %s AND o.id > %s
     ORDER BY o.id LIMIT %s
"""


def _timestamp(value):
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _rows(connection, statement, parameters):
    with connection.cursor() as cursor:
        cursor.execute(statement, parameters)
        names = [column.name for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]


def _page(tenant, station, product, rows, limit, project, cursor_field):
    visible = rows[:limit]
    return {
        "tenant": tenant, "station": station, "product": product,
        "limit": limit, "items": [project(row) for row in visible],
        "next_cursor": visible[-1][cursor_field] if len(rows) > limit else None,
    }


class PostgresReadStore:
    """Read-only projection of the checksum-pinned PostgreSQL reference facts."""

    def __init__(self, connection):
        self.db = connection

    def balance(self, tenant, station, product):
        with self.db.cursor() as cursor:
            cursor.execute(BALANCE_SQL, (tenant, station, product))
            balance = cursor.fetchone()[0]
        return {
            "tenant": tenant, "station": station, "product": product,
            "balance_litres": litres(int(balance)),
        }

    def movements(self, tenant, station, product, after, limit):
        rows = _rows(self.db, MOVEMENT_PAGE_SQL,
                     (tenant, station, product, after, limit + 1))

        def project(row):
            return {
                "id": row["id"], "tenant": row["tenant"],
                "station": row["station"], "product": row["product"],
                "kind": row["kind"], "quantity_litres": litres(row["quantity_milli"]),
                "reference": row["reference"], "actor": row["actor"],
                "created_at": _timestamp(row["created_at"]),
            }

        return _page(tenant, station, product, rows, limit, project, "id")

    def shift_page(self, tenant, station, product, after, limit):
        rows = _rows(self.db, SHIFT_PAGE_SQL,
                     (tenant, station, product, after, limit + 1))

        def project(row):
            scope = {"tenant": row["tenant"], "station": row["station"]}
            opened = {
                **scope, "id": row["open_id"], "shift_id": row["shift_id"],
                "product": row["product"], "opening_meter_litres": litres(row["open_milli"]),
                "actor": row["open_actor"], "created_at": _timestamp(row["open_created_at"]),
            }
            closed = None
            if row["close_id"] is not None:
                volume = row["closing_milli"] - row["close_opening_milli"]
                closed = {
                    **scope, "id": row["close_id"], "shift_id": row["shift_id"],
                    "product": row["product"],
                    "opening_meter_litres": litres(row["close_opening_milli"]),
                    "closing_meter_litres": litres(row["closing_milli"]),
                    "meter_volume_litres": litres(volume),
                    "ledger_dispensed_litres": litres(row["ledger_dispensed_milli"]),
                    "volume_variance_litres": litres(volume - row["ledger_dispensed_milli"]),
                    "rate_rupees_per_litre": rupees(row["rate_paise"]),
                    "expected_rupees": rupees(row["expected_paise"]),
                    "collected_rupees": rupees(row["collected_paise"]),
                    "cash_variance_rupees": rupees(row["collected_paise"] - row["expected_paise"]),
                    "actor": row["close_actor"],
                    "created_at": _timestamp(row["close_created_at"]),
                }
            approval = None
            if row["approval_id"] is not None:
                approval = {
                    **scope, "id": row["approval_id"], "shift_id": row["shift_id"],
                    "close_id": row["close_id"], "actor": row["approval_actor"],
                    "created_at": _timestamp(row["approval_created_at"]),
                }
            return {
                "shift_id": row["shift_id"],
                "state": "APPROVED" if approval else "CLOSED" if closed else "OPEN",
                "open": opened, "close": closed, "approval": approval,
            }

        return _page(tenant, station, product, rows, limit, project, "open_id")


def application(connection):
    """Expose only scoped GET balance, movement and shift reads.

    Authentication/authorization is supplied by the trusted outer boundary.
    The connection and its transaction lifecycle remain caller-owned.
    """
    reads = PostgresReadStore(connection)

    def app(environ, start_response):
        try:
            parts = environ.get("PATH_INFO", "").strip("/").split("/")
            if len(parts) not in (4, 5) or parts[:2] != ["v1", "stations"]:
                raise ApiError(404, "not_found")
            station = identifier(parts[2], "station")
            if not ((len(parts) == 4 and parts[3] in ("movements", "shifts")) or
                    (len(parts) == 5 and parts[3] == "stock")):
                raise ApiError(404, "not_found")
            if environ.get("REQUEST_METHOD") != "GET":
                raise ApiError(405, "method_not_allowed")
            principal = environ.get("fuelops.principal")
            authorize(principal, station, "stock:read")
            raw = environ.get("QUERY_STRING", "")
            if parts[3] == "stock":
                if raw:
                    raise ApiError(400, "invalid_query")
                product = identifier(parts[4], "product")
                result = reads.balance(principal.tenant, station, product)
            else:
                product, after, limit = page_query(raw)
                if parts[3] == "movements":
                    result = reads.movements(principal.tenant, station, product, after, limit)
                else:
                    result = reads.shift_page(principal.tenant, station, product, after, limit)
            return json_response(start_response, "200 OK", result)
        except ApiError as exc:
            statuses = {400: "400 Bad Request", 401: "401 Unauthorized",
                        403: "403 Forbidden", 404: "404 Not Found",
                        405: "405 Method Not Allowed"}
            return json_response(start_response, statuses[exc.status], {"error": exc.code})

    return app
