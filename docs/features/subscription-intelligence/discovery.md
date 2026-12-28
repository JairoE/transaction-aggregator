# Repository assessment

Inspected transaction-aggregator at `875e2c7`. This feature extends the single-owner application. The [operations guide](../../operations.md) remains the baseline for owner creation, database backups and trusted origins.

| Existing implementation | Consequence for this feature |
| --- | --- |
| [Models](../../../backend/app/models.py) and [Alembic](../../../backend/alembic/versions/0010_transaction_aggregates.py) use SQLAlchemy 2, aware UTC timestamps and SQLite. Current head is `0010`. | Add forward migrations in a single chain. Keep durable identity independent of transaction rows. |
| [Plaid adapter](../../../backend/app/services/plaid_client.py) maps name, merchant, description, primary category, amount, date, authorized date, currency and pending flag. No stored merchant entity ID or pending predecessor. | Add nullable provenance for future imports without extra network calls. Existing rows require conservative text matching. Missing ISO currency has historically defaulted to USD and cannot always be reconstructed. |
| [Reconciliation](../../../backend/app/services/sync_service.py) reads all pages, fences the worker, upserts by provider ID, hard-deletes removals and advances the cursor in the caller's transaction. | Recompute from committed posted evidence. Pending and replacement rows may have unrelated IDs. Do not treat an added event as proof of a new subscription. |
| [Disconnect](../../../backend/app/services/connection_service.py) deletes cards and transactions and leaves a token-free connection record. | Exclude unavailable sources from live estimates. Preserve only explicit decisions and disclosed historical snapshots independently. Do not retain raw provider credentials or copy the whole ledger into reports. |
| [Worker](../../../backend/app/services/sync_worker.py) and [lifespan](../../../backend/app/main.py) start in-process jobs with expiring leases. | Reuse lifecycle and database, clock injection and claim patterns. Keep report work and provider I/O out of sync transactions. The process must be awake for scheduling. |
| [Request dependencies](../../../backend/app/dependencies.py) own commit and rollback. Owner comes from the cookie. Writes use CSRF and origin validation. | Derive every owner from the session. Scope association lookups as well as parent resources. Flush inside services and let the caller commit. |
| [SPA middleware](../../../backend/app/middleware.py) makes root files immutable for one year. [Route guard](../../../frontend/src/app.tsx) drops the target on logout. | Revalidate worker and manifest. Add private no-store responses, safe report-only login continuation and session revalidation on restore. |
| React 19, Vite, TanStack Query, [dashboard](../../../frontend/src/dashboard/DashboardPage.tsx), [auth](../../../frontend/src/auth/AuthProvider.tsx) and [typed client](../../../frontend/src/api/client.ts) already exist. | Keep subscription queries owner-scoped and in memory. Use dedicated routes, reuse styles and regenerate OpenAPI types when the server contract changes. |

## Scope differences

The [all-transactions view](../all-transactions-view/PRD.md) preserves query state across views. Keep its signed cursor and pagination untouched. The [limitations](../transaction-limitations/PRD.md) and [saved aggregates](../saved-transaction-aggregates/PRD.md) include pending transactions. Subscription actuals require posted evidence. Limitations already support net totals despite older count-only copy. The [refresh flow](../refresh-transactions/PRD.md) separates cache reconciliation from potentially billable requests. Never trigger refresh for a subscription report.

## Verification surface

Use Python 3.12 and uv with [temporary migrated databases](../../../backend/tests/conftest.py). Run `make check` for pytest, Vitest, preview tests, TypeScript and Vite. Use `make e2e` with installed Chrome for the [packaged demo bank](../../../frontend/playwright.config.ts). The mobile project emulates a viewport. It cannot certify iPhone delivery. The normal pytest invocation excludes performance tests. Run affected scale tests explicitly. The [existing workflow](../../../.github/workflows/tri-review.yml) reviews PRs and does not run the application tests.
