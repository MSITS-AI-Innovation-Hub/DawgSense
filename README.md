# TruStory UI

Proof-of-concept front end for **TruStory**: advisory statement analysis decision support for Mississippi DPS / MBI.

Synthetic mock data by default. See [AGENTS.md](./AGENTS.md) for ownership and product rules. Backend contract: [docs/api-contract.md](./docs/api-contract.md). Teammate checklist: [docs/integration-checklist.md](./docs/integration-checklist.md).

## Quick start

```bash
npm install
npm run dev
```

## Data modes

Server-side env only (see `.env.example`):

| Variable | Purpose |
| --- | --- |
| `TRUSTORY_DATA_MODE` | `auto` (default), `mock`, or `live` |
| `TRUSTORY_FALLBACK` | `auto` (default), `ask`, or `off` |
| `TRUSTORY_API_BASE_URL` | Backend base URL |
| `TRUSTORY_API_KEY` | Server-side API key (never `NEXT_PUBLIC_`) |
| `TRUSTORY_REQUEST_TIMEOUT_MS` | Proxy timeout (default 15000) |

`auto` mode uses live only when base URL and key are set **and** health succeeds; otherwise demo. On live failure, `TRUSTORY_FALLBACK` switches the whole session to demo (`auto`), asks first (`ask`), or keeps live with Retry (`off`). Demo and live never mix.

The top bar always shows **DEMO DATA** or **LIVE: AWS**. Pages call `@/lib/api`; the facade selects the provider from the session data source.

## Local mock backend (no AWS)

```bash
npm run mock:live
```

Then set in `.env.local`:

```
TRUSTORY_DATA_MODE=live
TRUSTORY_API_BASE_URL=http://localhost:4010
TRUSTORY_API_KEY=test
```

Optional env for the mock server:

| Variable | Values | Purpose |
| --- | --- | --- |
| `MOCK_LIVE_DATASET` | `harbor` (default), `eval` | Harbor Street fixture vs synthetic evaluation set |
| `MOCK_LIVE_FORMAT` | `ui` (default), `raw` | UI shapes vs Transcribe/Bedrock wrappers |
| `MOCK_LIVE_SCENARIO` | `ok` (default), `slow`, `error500`, `bad_flag`, `quarantine`, `down` | Failure drills (see below) |
| `TRUSTORY_REQUEST_TIMEOUT_MS` | number (default 15000) | Used by `slow` (delay = timeout + 1s) |

`MOCK_LIVE_SCENARIO` values:

| Scenario | Behavior |
| --- | --- |
| `ok` | Normal responses |
| `slow` | Every route except `/health` waits for the proxy timeout plus 1 second |
| `error500` | Every route except `/health` returns HTTP 500 with `{ "error": { "code": "upstream_error", "message": "Upstream request failed." } }` |
| `bad_flag` | Flags responses omit the excerpt on side `b` (missing attribution) |
| `quarantine` | First statement of the first case has `processingStatus` `quarantined` and `scanResult` `infected` |
| `down` | `/health` works; every other route closes the connection |

Example (PowerShell):

```powershell
$env:MOCK_LIVE_SCENARIO="error500"; npm run mock:live
```

## Scripts

| Script | Purpose |
| --- | --- |
| `npm run build` | Production build |
| `npm test` | Adapter unit tests (vitest) |
| `npm run check:secrets` | Fail on hardcoded secrets / unsafe `NEXT_PUBLIC_` patterns |
| `npm run check:dashes` | Fail on em/en dashes in copy |
| `npm run mock:live` | Contract mock server on port 4010 |
| `npm run preflight` | Demo readiness checks (health, read, schema) |
| `npm run demo` | Playwright demo recording |

## Public deployment

Keep Vercel in mock mode until authentication is added. Do not put API keys in `NEXT_PUBLIC_` variables.
