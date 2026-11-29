# Secret-safe request telemetry v1 — synthetic reference

This focused Platform / Security / QA slice addresses the operational logging
boundary left open by the [synthetic JWKS verifier](synthetic-jwks-verifier-v1.md).
It is a request telemetry adapter, **not** a durable audit log, production
monitoring system, identity provider or deployment configuration.

## Contract

`backend/request_telemetry.py` wraps the complete WSGI application, outside
the [verified identity boundary](verified-identity-adapter-v1.md), and emits
one event when the response iterable completes or closes. The injected sink
receives only:

| Field | Meaning |
| --- | --- |
| `event` | Fixed `http_request` |
| `request_id` | Server-generated UUID4 hex; returned as `X-FuelOps-Request-ID` |
| `method` | Allowlisted HTTP method, otherwise `OTHER` |
| `route` | Fixed route template label or `unmatched`; never a raw path |
| `status` | Response status code, or 500 if no response started |
| `outcome` | `ok`, `rejected` (4xx), or `error` (5xx/exception) |
| `duration_ms` | Nonnegative monotonic elapsed milliseconds; zero if clock unavailable |

The server-generated ID replaces any application-provided header of the same
name and ignores incoming request IDs. Route labels never contain station,
product, shift or other path identifiers. No request/response body, raw URL,
query, headers, Authorization value, token, claims, tenant, actor, station,
reference, idempotency key, exception text or key material is emitted. The
adapter does not mutate authorization or persistence behavior.

Compose it outside identity so 401 and 403 outcomes are observed:

```python
app = RequestTelemetry(
    VerifiedIdentityMiddleware(stock_or_shift_app, verifier, issuer, audience),
    emit=synthetic_event_sink,
)
```

The sink is injected and best-effort: sink exceptions do not alter API
responses. Application exceptions propagate to the host after a bounded
error event. If a streaming response fails after headers were sent, the event
retains the started status and marks the outcome `error`. A server that closes
an iterable without consuming it still produces one event. A hosting server
must follow the WSGI iterable close contract.

## Verification

    python -m unittest discover -s backend -p 'test_*.py' -v

Synthetic tests cover 201/200 idempotent replay, 401, 403, 404, 409, route
classification, caller-data exclusion, generated correlation IDs, exception
and streaming completion, sink failure and invalid clocks. The tests use only
in-memory SQLite and synthetic claims; no network, real credentials or
station data are used.

Production adoption still requires a reviewed structured sink, retention and
access controls, alerting, backpressure and failure policy, request-ID
propagation policy, privacy/security review and UAT. Do not use this adapter
as a substitute for append-only business audit facts or a security audit
trail. No production connection, merge or deployment is part of this slice.
