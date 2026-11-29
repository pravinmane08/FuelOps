# Verified identity boundary v1 — synthetic reference slice

This slice extends the [stock API](stock-api-v1.md) and
[shift lifecycle API](shift-close-api-v1.md) with a fail-closed WSGI
verified-claims boundary. It is **not** a production OIDC implementation or
a substitute for a cryptographic token verifier.

## Integration contract

`backend/identity_adapter.py` provides
`VerifiedIdentityMiddleware(app, verifier, issuer, audience, clock=...)`.
The injected verifier receives an opaque Bearer token and must authenticate
it cryptographically before returning a claims dictionary. A real integration
must validate the signature, allowed algorithm, issuer, key provenance and
rotation against a trusted identity provider. A decoder that only parses
JWT claims is **not** a verifier. The reference tests use a deterministic
synthetic verifier, not real tokens, keys or credentials.

The middleware independently validates:

- exact configured `iss` and an `aud` string/list containing the configured audience;
- numeric, finite `exp` (strictly later than the current time) and optional
  `nbf` (not later than the current time);
- bounded identifier claims `sub` (actor) and `tenant`;
- an allowlisted `role` (`viewer`, `operator`, `supervisor`);
- a nonempty, duplicate-free list of at most 100 valid `stations`.

Only the verified claims populate `fuelops.principal`. Caller-supplied
principal values and identity headers are ignored. Missing, malformed,
unverified or invalid claims return a generic 401 without echoing tokens or
claims. The existing API still enforces station scope and role permissions
(403) and tenant isolation. Unexpected verifier failures propagate to the
hosting server; they must never be treated as authenticated requests.

Synthetic composition:

```python
import sqlite3
from identity_adapter import VerifiedIdentityMiddleware
from stock_api import StockStore
from shift_api import application

store = StockStore(sqlite3.connect(":memory:"))
app = VerifiedIdentityMiddleware(
    application(store),
    verifier=trusted_verifier,  # injected; never a decode-only function
    issuer="https://issuer.synthetic.invalid",
    audience="fuelops-synthetic",
)
```

The example names are synthetic and are not deployment configuration.
Do not log Authorization headers, tokens, full claims or credentials. The
middleware itself does not log or persist them. The API records only the
validated actor and scope in its existing audit facts.

## Verification and boundaries

```sh
python -m unittest discover -s backend -p 'test_*.py' -v
```

Tests cover valid authentication and idempotent writes, missing/malformed
Bearer tokens, rejected verification, issuer/audience/time claims, malformed
scope claims, role/station/tenant isolation, and attempts to override the
verified principal with headers. All fixtures are synthetic and use
in-memory SQLite.

Production identity-provider integration, key rotation and outage testing,
PostgreSQL migrations/concurrency, operational logging, security review and
UAT remain outstanding. No production credentials, real station data,
deployment or merge are part of this slice.
