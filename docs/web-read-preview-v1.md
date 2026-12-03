# Authenticated web read preview v1 — synthetic integration reference

This focused Web / Backend / Security / QA slice consumes the
[authenticated dashboard read API](dashboard-read-api-v1.md). It is an
opt-in, read-only integration preview, separate from the
[offline fixture dashboard](web-dashboard-v1.md). It does not connect
production data, provide an identity provider, store browser tokens, issue
commands or claim production readiness.

## Contract

Serve `web/read-preview.html` and the API from the **same origin** behind a
trusted authentication boundary. The hosting boundary must establish the
verified principal; this client does not accept, persist or inject bearer
tokens, tenant or actor. The reference WSGI identity adapter expects a
verified bearer at its trusted boundary; a real gateway/session integration
must be designed and reviewed separately. Do not expose the reference adapter
or use production credentials for this preview.

The client issues only same-origin `GET` requests with
`credentials: same-origin`, `cache: no-store`, redirect rejection and
JSON acceptance. It reads the scoped balance independently from the
movement and shift keyset pages. Station/product identifiers and page size
are validated before requests; tenant and actor are never query parameters.
Every response is checked for tenant/station/product scope, bounded page
size, ordered positive fact IDs, cursor consistency and lifecycle shape.
The preview rejects cross-response tenant changes and clears all facts on
authentication, authorization, schema or transport failure. It aborts stale
requests when the scope changes and does not infer a complete balance from
a partial movement page.

Movement and shift streams have independent previous/next cursor history.
Empty pages are explicit. OPEN shifts show `Not closed` rather than invented
reconciliation values. No token, response body, raw error or caller-controlled
HTML is rendered. This is a reference for synthetic API responses, not a
production browser authentication or deployment design.

## Verification

```sh
node --test web/*.test.mjs
python -m unittest discover -s backend -p 'test_*.py' -v
```

The Node tests use synthetic mocked JSON responses only. They cover
same-origin GET configuration, identifier and pagination bounds, scope
mismatch, ordered cursors, lifecycle facts, empty/error responses, and the
accessible read-only preview contract. They do not launch a browser or
contact a live API. CI runs the existing web, mobile, backend and PostgreSQL
jobs independently.

Production work remains: reviewed gateway/session authentication and CSRF
policy, browser/device/accessibility and UAT testing, PostgreSQL read
integration and query plans, privacy/security review, operational logging
and deployment configuration. No production connection, credentials, merge
or deployment is part of this slice.
