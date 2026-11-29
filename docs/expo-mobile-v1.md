# Expo mobile v1 — synthetic offline reference

This is the first focused Mobile / Expo workstream. It is a read-only native
viewer for the same synthetic stock and shift facts as the
[web dashboard](web-dashboard-v1.md). It is not an authenticated API client,
a production mobile app, a deployment or a substitute for server-side scope
enforcement.

## What it demonstrates

- Station, product and shift selection with accessible radio controls and
  dependent selection reset on station/product changes.
- Scoped receipt, dispense and balance totals, movement facts, OPEN/CLOSED/
  APPROVED state, meter and ledger volume, cash and volume variance, and
  approval actor. OPEN shifts show "Not closed" rather than invented values.
- The same validated integer milli-litre/paise projection and synthetic
  fixture as the web viewer. Station B deliberately reuses IDs from station A.
- Fail-closed fixture validation and an unavailable state that displays no
  facts when validation fails. No network requests, tokens, storage, commands
  or production data are used by the viewer.

## Run locally

Use Node 20+ and an Expo-compatible local simulator/device. From the repository
root:

    cd mobile
    npm install
    npm run start

The start script uses Expo offline mode. Install dependencies before going
offline; use the local simulator or an already configured Expo development
environment. Do not connect production credentials or station data. Metro
watches the sibling `web` directory so the mobile app imports the exact shared
fixture and projection; run Expo from `mobile`, not the repository root.
This is a local preview only, not a deployment or an app-store build.

## Test

From the repository root:

    node --test mobile/*.test.mjs
    node --test web/*.test.mjs
    python -m unittest discover -s backend -p 'test_*.py' -v

The mobile contract tests use Node's built-in runner and do not install Expo
or launch a simulator in CI. They cover scope transitions, cross-station ID
reuse, invalid facts, the Expo/Metro configuration and the offline accessible
UI contract. GitHub CI runs backend, web and mobile jobs separately.

Production integration remains outstanding: authenticated read APIs,
server-side tenant/station enforcement, loading/empty/error states against
live data, pagination, native build and device/accessibility/UAT testing,
security review, operational logging and deployment configuration. No native
build or device execution is claimed by these contract tests.

## Synthetic read preview

The separate [mobile read preview](mobile-read-preview-v1.md) demonstrates
opt-in, read-only scoped balance and cursor pages using an in-memory synthetic
transport. It does not change the offline fixture viewer or connect to a live
API.
