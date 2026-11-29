# Shift-close API v1 — synthetic reference slice

This slice extends the [stock movement API](stock-api-v1.md) with an
immutable shift-close snapshot. It is a standard-library WSGI + SQLite
reference, not a production shift lifecycle or authentication system.

## Contract

| Method | Path | Permission | Result |
| --- | --- | --- | --- |
| POST | /v1/stations/{station}/shifts/open | stock:write | 201 new open; 200 exact replay |
| POST | /v1/stations/{station}/shifts/close | stock:write | 201 new close; 200 exact replay |
| POST | /v1/stations/{station}/shifts/approve | shift:approve | 201 new approval; 200 exact replay |
| GET | /v1/stations/{station}/shifts/{shift_id} | stock:read | 200 stored close; 404 absent |
| GET | /v1/stations/{station}/shifts/{shift_id}/lifecycle | stock:read | 200 lifecycle snapshot; 404 absent |

Commands require `Content-Type: application/json` and an
`Idempotency-Key` header. Open the shift first with this synthetic body:

```json
{"shift_id":"shift-001","product":"diesel","opening_meter_litres":"100.000"}
```

The close must use the same shift ID, product and opening meter snapshot.
Synthetic close example:

```json
{"shift_id":"shift-001","product":"diesel","opening_meter_litres":"100.000","closing_meter_litres":"150.000","rate_rupees_per_litre":"60.00","collected_rupees":"2990.00"}
```

Meter readings are nonnegative decimal strings with up to three fractional
digits. The closing reading must be at least the opening reading. Rate and
collected cash are nonnegative decimal strings with up to two fractional
digits; rate must be positive. The API stores integer milli-litres and paise,
rounding expected cash half-up to the nearest paise. It returns:

- meter volume = closing minus opening;
- ledger dispensed = sum of matching `DISPENSE` movements for the same
  tenant, station, product and `reference=shift_id`;
- volume variance = meter volume minus ledger dispensed;
- expected cash = meter volume times rate;
- cash variance = collected minus expected.

A variance is evidence for review, not an automatic correction or rejection.
The open, close and approval are separate append-only facts. Approval requires
a supervisor and a closed shift; its body is `{"shift_id":"shift-001"}`.
The lifecycle read returns `OPEN`, `CLOSED` or `APPROVED` with the stored
open, close and approval snapshots (missing later facts are null). A close
without an open returns 409 `shift_not_open`; a different product or opening
meter returns 409 `shift_open_mismatch`; approval before close returns 409
`shift_not_closed`. Reopen is deliberately unsupported.

The close, ledger snapshot and actor/time are stored in one SQLite write
transaction. Shift IDs and idempotency keys are scoped to tenant and station
and to each command type.
An exact replay by the same actor returns the original snapshot. A changed
payload/actor with the same key or a second close for the same shift returns
409. After close, a new `DISPENSE` with the same tenant, station and
`reference=shift_id` returns 409 `shift_already_closed`, regardless of
product. Exact replays of movements committed before close still return 200;
`RECEIPT` movements are not shift ledger movements and remain allowed.
Database triggers reject close updates/deletes and late dispense inserts.
The `POST .../shifts/close` command is dispatched by method, so a stored
shift whose ID is `close` remains readable through the GET route.

The adapter requires the trusted `fuelops.principal` described in
[stock API v1](stock-api-v1.md). Viewers can read; operators and supervisors
can open, close and read; only supervisors can approve. Tenant/station scope
is enforced on every operation. Identity headers are ignored. Database guards
require a matching open before close and a matching close before approval, and
reject updates/deletes of open and approval facts.

## Run tests

```sh
python -m unittest discover -s backend -p 'test_*.py' -v
```

Use `shift_api.application(stock_api.StockStore(connection))` to compose
shift and stock routes on one connection per worker. Tests use in-memory
SQLite and synthetic identifiers only.

Production work remains: reopen/correction policy, trusted identity integration,
PostgreSQL migrations and concurrency tests, operational logging, security
review and UAT. No production credentials, real station data, deployment or
merge are part of this slice.
