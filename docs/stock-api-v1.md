# Stock movement API v1 — synthetic reference slice

This slice implements the first backend API/ledger workstream. It is a
standard-library WSGI + SQLite reference implementation, not a deployed
service or a production authentication system.

## Contract

| Method | Path | Permission | Result |
| --- | --- | --- | --- |
| POST | /v1/stations/{station}/movements | stock:write | 201 new movement; 200 exact replay |
| GET | /v1/stations/{station}/stock/{product} | stock:read | 200 current balance |

POST requires `Content-Type: application/json` and an `Idempotency-Key`
header. Example synthetic body:

```json
{"product":"diesel","kind":"RECEIPT","quantity_litres":"100.125","reference":"synthetic-delivery-001"}
```

Quantities are positive decimal strings with up to three fractional digits,
stored as integer milli-litres. `RECEIPT` increases stock and `DISPENSE`
decreases it. A dispense that would make stock negative returns 409 without
appending a movement. The key is scoped to tenant and station; an exact
replay by the same actor returns the original movement, while a different
payload or actor returns 409. Keys and identifiers are bounded and validated.

The adapter requires a trusted upstream authentication middleware to inject
`fuelops.principal` into the WSGI environment. The value must be a
`stock_api.Principal` with tenant, actor, role and allowed station IDs.
Identity headers are deliberately ignored. Viewers can read; operators and
supervisors can read and write. Tenant and station scope are enforced on every
operation. The store records actor and UTC creation time and has database
triggers rejecting movement updates and deletes.

## Run tests

```sh
python -m unittest discover -s backend -p 'test_*.py' -v
```

The tests use only in-memory SQLite and synthetic identifiers. The WSGI
adapter is constructed with `application(StockStore(connection))`. Use one
SQLite connection per worker. Production work still requires a verified
identity provider, PostgreSQL migrations and concurrency tests, operational
logging, deployment configuration, and security review. No production
credentials, real station data, deployment or merge are part of this slice.
