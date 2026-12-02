# Web dashboard v1 — synthetic offline reference

This is the first focused Web dashboard workstream. It is a static,
read-only fixture viewer for the stock and shift lifecycle concepts in
[stock API v1](stock-api-v1.md) and [shift lifecycle v1](shift-close-api-v1.md).
It is **not** a production dashboard, authenticated API client, deployment
or substitute for server-side authorization.

## What it demonstrates

- Station, product and shift selectors with explicit tenant/station scope.
- Receipt, dispense and balance totals plus scoped movement facts.
- OPEN, CLOSED and APPROVED shift states; meter volume, shift ledger volume,
  volume variance, expected/collected cash and cash variance.
- Integer milli-litre and paise arithmetic, including half-up cash rounding.
- Responsive layout, semantic tables, labelled controls and live status text.
- Fail-closed fixture validation: invalid IDs, duplicate scoped facts,
  unknown products, invalid shift references, negative stock, invalid
  lifecycle facts and unsafe integer arithmetic are rejected.

The fixtures are deliberately synthetic and offline. The dashboard does not
fetch data, accept tokens, store browser state, issue commands or make
authorization decisions. Station B deliberately reuses product, movement and
shift IDs from station A to demonstrate that projection is station-scoped.
An OPEN shift displays "Not closed" rather than inventing reconciliation
values.

## Run locally

From the repository root, serve the static directory on loopback:

    python -m http.server 8000 --bind 127.0.0.1 --directory web

Open http://127.0.0.1:8000 in a browser. Stop the local server with Ctrl+C.
This is a local preview only, not a deployment.

## Test

    node --test web/*.test.mjs
    python -m unittest discover -s backend -p 'test_*.py' -v

The web tests use Node's built-in test runner and no third-party packages.
They cover fixture integrity, scope isolation, ledger and cash reconciliation,
rounding, invalid facts, and the offline/read-only UI contract. GitHub CI
runs the backend and web suites as separate jobs.

Production integration remains outstanding: authenticated same-origin
read APIs, server-side scope enforcement, pagination, error/empty/loading
states against live data, accessibility and browser/UAT review, security
review, operational logging and deployment configuration. Do not connect
real station data or credentials to this fixture viewer.


## Synthetic authenticated API preview

`dashboard-api-preview.html` is an opt-in, read-only browser page for the
existing authenticated dashboard API. It does not replace the default offline
fixture dashboard. `dashboard-read-client.mjs` reads only the same-origin
balance, movement and shift endpoints with `GET`, `credentials: same-origin`,
`cache: no-store` and redirect rejection. It never accepts or stores a
browser Bearer token, sends a tenant/actor selector, persists browser state or
issues a command. It validates the returned station/product scope, tenant
consistency across resources, ordered fact IDs and bounded server cursors.
The page exposes movement and shift "load more" controls and explicit
authentication, authorization, loading, empty and unavailable states.

`backend/postgres/dashboard_preview_host.py` is a synthetic host boundary for
this preview. It serves a strict static-asset allowlist and only the GET
balance/movement/shift routes. A trusted injected resolver maps the opaque
`fuelops_preview_session` cookie to a synthetic token; the host strips any
caller-provided Authorization header, principal and cookie before invoking
the existing verified-identity middleware. The test resolver and tokens are
fixtures only. This module does not issue sessions, cookies or real tokens,
and is not a production session implementation.

Verification: `node --test web/*.test.mjs` and
`python -m unittest discover -s backend -p 'test_*.py' -v`. Host tests use
in-memory SQLite and synthetic identities only. The original offline fixture
dashboard remains the default and requires no network.
