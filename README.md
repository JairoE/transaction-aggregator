# Transaction Aggregator

“The design favors privacy and operational simplicity for one owner. At larger scale, I’d move from SQLite to Postgres and separate the worker behind an external queue.”

A private, single-owner, local-first web app for searching credit-card
transactions across Capital One, Chase, Citi, and Wells Fargo from one search
box. Connections go through Plaid; transactions are cached in local SQLite, so
search never calls a bank and keeps working offline.

One search field sits above the default **All cards** grid of card panels.
Searching `Paze` returns every match while keeping results grouped card by card;
each card paginates independently and remains visible with an explicit zero-match
state. The dashboard also includes an **All transactions** view for reviewing
the same local cache in one globally ordered aggregate table. Switch views next
to the fleet summary without changing the submitted query. See the
[All Transactions View PRD](docs/features/all-transactions-view/PRD.md) for the
full behavior and API contract.

The dashboard’s **Check for new transactions** action creates one durable run
across every active bank connection. It returns immediately, reports progress,
and keeps the existing cached rows usable while a background worker requests
eligible provider updates and reconciles the local cursor. It does not promise
bank-real-time data. Production use is opt-in after confirming Plaid access and
billing; see the [Refresh Transactions Button PRD](docs/features/refresh-transactions/PRD.md)
for the recovery, cooldown, and scale contract.

Transaction limitations add informational count alerts—never transaction
blocking—evaluated entirely from the local cache. Rules can target every card
or selected cards, count pending transactions, and use all available history,
a rolling number of days, or an inclusive fixed date range. Qualifying alerts
remain grouped per card on the dashboard. See the
[transaction limitations PRD](docs/features/transaction-limitations/PRD.md)
for the full behavior contract.

## Preview a branch with zero local configuration

```bash
make preview
```

This installs dependencies, builds the frontend, generates temporary secrets,
migrates a disposable SQLite database, creates a preview owner, and starts the
real application with the deterministic demo banks. It does not read or create
`backend/.env` or `backend/data/`. Open the URL and use the random password
printed by the command; pressing Ctrl-C stops the server and removes the
temporary database.

If port 8000 is busy, the command automatically selects an available port. To
preview through a tunnel with a known HTTPS URL, configure the tunnel to point
at the local port and run:

```bash
PREVIEW_PORT=8000 PREVIEW_BASE_URL=https://your-tunnel.example.com make preview
```

Open `PREVIEW_BASE_URL`, not the local target. The preview derives its trusted
host, CSRF origin, and secure-cookie settings from that URL. Preview mode always
uses disposable demo data and never reads real Plaid credentials.

## Run it persistently (demo bank, no credentials needed)

```bash
make install
```

```bash
make keys
```

Copy `.env.example` to `backend/.env`, paste in the two generated secrets, and
leave `ENVIRONMENT=demo`.

```bash
make migrate
```

```bash
make owner EMAIL=you@example.com
```

```bash
make serve
```

Open http://127.0.0.1:8000 and sign in. `ENVIRONMENT=demo` runs a
deterministic in-process fixture bank — four institutions, eight credit cards,
and ten `Paze` transactions — so the whole flow works without a Plaid account
and without touching the network.

## Run it against real Plaid

Set `ENVIRONMENT=sandbox` to exercise the real Plaid API without spending
anything, or `ENVIRONMENT=production` to connect actual bank accounts. Both
need your Plaid `PLAID_CLIENT_ID`/`PLAID_SECRET` in `backend/.env`; production
additionally requires a stable HTTPS URL in `PUBLIC_BASE_URL`, with
`{PUBLIC_BASE_URL}/oauth-return` registered as the OAuth redirect URI in the
Plaid dashboard. [docs/operations.md](docs/operations.md) covers the tunnel
setup, key rotation, backups, and the full troubleshooting table.

```bash
make serve
```

**Open the HTTPS URL from `PUBLIC_BASE_URL` — not `http://127.0.0.1:8000`.**
Whenever `PUBLIC_BASE_URL` is `https://`, the session cookie is marked `Secure`,
and a browser will not store or return a `Secure` cookie over plain HTTP: you
will appear signed out immediately after a successful sign-in. In `production`
the CSRF origin allowlist also narrows to exactly `PUBLIC_BASE_URL` — the
`localhost:5173` exceptions apply only to `demo`, `sandbox`, and `test` — so
requests from any other origin come back as `403 ORIGIN_INVALID`. `make serve`
builds the frontend and serves it from the backend's own origin for this
reason; don't put `make dev` (Vite on `:5173`) in front of a production API.

Two things to know before connecting a real bank:

- **Plaid's Trial plan allows 10 production Items, cumulatively.** Removing a
  connection does not give the slot back, and a connection that fails after the
  Item was created still consumes one. The app keeps tombstone rows so its
  count stays honest with Plaid's; `GET /api/connections` reports
  `production_item_count` against the limit.
- **`backend/.env` and `backend/data/` are gitignored**, so they do not travel
  with a branch, merge, or worktree. Moving your setup somewhere else means
  copying those two by hand — the encryption key in `.env` is what decrypts the
  stored Plaid access tokens, so a mismatched key silently invalidates every
  existing connection. Use `make preview` instead when reviewing an isolated
  branch and persistent data is unnecessary.

## Other commands

```bash
make check
```

Runs the backend suite, the frontend suite, TypeScript, and the production
build. `make preview` launches a disposable full-stack demo; `make dev` runs
the Vite dev server against a separately running API; `make e2e` runs the
Playwright flows.

```bash
make sync
```

Reinstalls dependencies and applies migrations. Run it after pulling a merged
branch — stale `node_modules` or an un-migrated schema will otherwise surface
as a confusing `make serve` failure. It does not touch `backend/.env` or
`backend/data/`.

## Layout

- `backend/` — FastAPI, SQLAlchemy 2, Alembic, SQLite in WAL mode with an FTS5
  trigram index; owns authentication, encrypted Plaid tokens, the durable sync
  job worker, and webhooks.
- `frontend/` — React 19, Vite, TanStack Query and Virtual, `react-plaid-link`.
- `docs/PRD.md` — requirements. `docs/operations.md` — setup and runbook.

## Security posture

Bank credentials are only ever entered in bank- or Plaid-hosted screens. Plaid
access tokens are encrypted with AES-256-GCM under a key held outside the
database and bound to the row that owns them. Passwords use Argon2id; session
tokens are stored only as SHA-256 hashes. The database and its directory are
owner-readable only, and logs redact credentials, tokens, and transaction text.
Full-disk encryption on the host is a prerequisite, not a suggestion.
