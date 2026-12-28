# Subscription Intelligence implementation plan

The [product journeys](PRD.md), [contracts](contracts.md), [money and detection rules](financial-rules.md), [delivery protocol](delivery.md) and [evaluation gates](evaluation.md) govern these tasks. This plan defines ownership. The orchestrator keeps live state and evidence separately.

## Dependency graph

Each row lists every direct prerequisite. A dash means none. Estimates include generated files and tests. Zero means assessment or coordination without an empty PR. Release a task when its own prerequisites are verified on main, regardless of wave.

| ID | Needs | Files | Owner | Task |
| --- | --- | ---: | --- | --- |
| SI-00A | - | 5 | Architecture agent | Repository investigation and PRD |
| SI-00B | SI-00A | 5 | Principal architecture agent | Architecture and implementation contracts |
| SI-00C | - | 1 | CI engineer | Subscription PR application checks |
| SI-00D | - | 1 | Test remediation engineer | Repair stale acceptance heading |
| SI-01A | SI-00B | 7 | Database engineer | Subscription persistence foundation |
| SI-01B | SI-00B | 6 | Evaluation engineer | Evaluation dataset foundation |
| SI-01C | SI-00B | 8 | Notification engineer | Notification transport foundation |
| SI-01D | SI-00B | 5 | Financial reporting engineer | Shared reporting domain types |
| SI-02A | SI-01A, SI-01B, SI-01D | 6 | Detection engineer | Merchant normalization and stream grouping |
| SI-02B | SI-00B, SI-01D | 4 | Background processing engineer | Scheduling foundation |
| SI-02C | SI-01A, SI-01C | 7 | Notification persistence engineer | Notification persistence and outbox |
| SI-02D | SI-02A | 6 | Detection algorithm engineer | Recurrence classification |
| SI-02E | SI-02C | 5 | Background notification engineer | Notification delivery worker |
| SI-03A | SI-01B, SI-02D | 7 | Evaluation engineer | Detection evaluation harness |
| SI-03B | SI-02D, SI-01D | 8 | Subscription domain engineer | Subscription lifecycle and reconciliation |
| SI-03C | SI-01D, SI-02C | 6 | Database engineer | Reporting persistence |
| SI-03D | SI-03B, SI-03C, SI-02B | 8 | Financial reporting engineer | Financial aggregation engine |
| SI-03E | SI-03B, SI-03D, SI-04D | 10 | Backend API engineer | Subscription management API |
| SI-04A | SI-03D, SI-03E | 9 | Backend API engineer | Reporting API |
| SI-04B | SI-02B, SI-03D, SI-02E, SI-04C, SI-04D | 7 | Background processing engineer | Scheduled reporting execution |
| SI-04C | SI-02E, SI-04A | 9 | Notification API engineer | Push registration API |
| SI-04D | SI-03B | 9 | Backend integration engineer | Transaction synchronization integration |
| SI-05A | SI-03E | 11 | Frontend engineer | Subscription dashboard foundation |
| SI-05B | SI-05A | 8 | Frontend engineer | Subscription details and management |
| SI-05C | SI-04A, SI-05A | 10 | Frontend reporting engineer | Historical reports and mobile views |
| SI-05D | SI-04C, SI-05A | 11 | PWA and notification engineer | iPhone registration and service worker |
| SI-05E | SI-05C, SI-05D, SI-05B | 7 | Frontend integration engineer | Notification deep linking |
| SI-05F | SI-04B, SI-05D | 6 | Infrastructure engineer | Local operation and deployment support |
| SI-06A | SI-04A, SI-04B, SI-04C, SI-04D, SI-05A, SI-05B, SI-05C, SI-05D, SI-05E, SI-05F, SI-00D | 7 | Integration testing engineer | End-to-end application tests |
| SI-06B | SI-04B, SI-04D, SI-05E | 6 | Reliability engineer | Reliability verification |
| SI-06C | SI-04A, SI-04B, SI-04C, SI-04D, SI-05E, SI-05F | 0 | Independent security reviewer | Independent security and privacy review |
| SI-06D | SI-03A, SI-03D, SI-04D | 0 | Independent evaluation engineer | Detection accuracy verification |
| SI-06E | SI-05B, SI-05C, SI-05D, SI-05E | 0 | Independent frontend reviewer | UX and accessibility verification |
| SI-07A | SI-06A, SI-06B, SI-06C, SI-06D, SI-06E | 0 | Orchestrator with delegated specialists | Remediation |
| SI-07B | SI-07A | 6 | Documentation engineer | Documentation and operating guide |
| SI-07C | SI-07A, SI-07B, SI-00C | 0 | Orchestrator and fresh independent reviewer | Final integrated acceptance |

Differences from [§17](orchestrator.md) reflect the existing app. SI-00C and SI-00D run independently. SI-02A and SI-03B consume SI-01D types. SI-03D needs the calendar rules. SI-03E waits for shared financial summaries and SI-04D's provenance, disconnect purge and advance disclosure. SI-04D rises from six to nine files for that integration. SI-04A then SI-04C then SI-04B serialize API and worker registration. SI-05A establishes browser routes before page modules. SI-05E waits for all modules. SI-06A requires the baseline repair. SI-07C requires the hosted checks. No task may import an unmerged sibling.

## Exclusive path reservations

Paths below expand from the repository root. `D` is `docs/features/subscription-intelligence`, `B` is `backend/app`, `T` is `backend/tests`, `F` is `frontend/src`, `S` is `F/subscriptions`. Braces list alternatives. A trailing slash reserves that subtree except where specific children are assigned. Tests named below are owned together with their task. Any additional shared-file change needs a new assignment before editing.

- **M** means `B/models.py` and `backend/alembic/env.py` for metadata registration. Each migration is under `backend/alembic/versions/`. Registration passes only along SI-01A → SI-02C → SI-03C. The first owner creates each package initializer. Others import concrete modules directly.
- **A** means `B/main.py` for route inclusion before SPA and `F/api/{openapi.json,generated.ts}` via `pnpm --dir frontend generate:api`. Ownership passes SI-03E → SI-04A → SI-04C. SI-04B takes only `B/main.py` next. Neither workers nor UI edit generated output. Check regenerated types against the target branch on every API change.

| ID | Owned paths | Required test and observable acceptance |
| --- | --- | --- |
| SI-00A | `D/{orchestrator,PRD,discovery,detection,phone-reference}.md` | Check repository references, compare four detection options and phone patterns, distinguish verified behavior, MVP and limits. |
| SI-00B | `D/{contracts,financial-rules,delivery,evaluation,implementation-plan}.md` | Validate links, graph, unique ownership, coverage and compatibility of foundation interfaces. |
| SI-00C | `.github/workflows/subscription-checks.yml` | Verify read-only hosted PR merge checks and manual run, pinned checkout without persisted credentials, locked installs, timeouts, cancellation, one Alembic head and make check without secrets. |
| SI-00D | `frontend/e2e/transaction-limitations.spec.ts` | Reproduce stale heading, preserve all flow assertions, pass both projects and full packaged suite. |
| SI-01A | `M, 0011_subscriptions.py, B/subscriptions/{__init__,models,store}.py, T/migrations/test_subscriptions.py` | Test populated migration round trip, version uniqueness, cross-owner insert rejection and retained decisions after source removal. |
| SI-01B | `T/si_data/` | Validate versioned fixture generator, all scenario labels, separate families and temporal replay with fixed seeds. |
| SI-01C | `backend/{pyproject.toml,uv.lock}, B/config.py, B/push/{__init__,transport,identity}.py, T/services/test_push_{transport,identity}.py` | Confirm compatible cryptography upgrade and old ciphertext, JWT and session regressions. Test persistent VAPID, fake outcomes, invalid endpoints, no redirect or secret leakage. |
| SI-01D | `B/reporting/{__init__,domain,money}.py, T/services/test_reporting_{domain,money}.py` | Test signed money, rational rounding, currency rejection, period bounds, all six rates and snapshot serialization. |
| SI-02A | `B/subscriptions/{grouping,merchant,eligibility}.py, T/services/test_si_{grouping,merchant,eligibility}.py` | Test processor collisions, distinct plans, replay, removal and pending replacement. Negative controls never become extra purchases. |
| SI-02B | `B/reporting/schedule.py, T/services/test_si_{slots,periods,catchup}.py` | Test both modes, leap days, DST, missed slots and changes at the due instant. |
| SI-02C | `M, 0012_push.py, B/push/{models,outbox,devices}.py, T/migrations/test_push.py` | Verify encryption, global endpoint uniqueness, registration races, rollback, owner isolation, one event per device and downgrade. |
| SI-02D | `B/subscriptions/{detection,cadence,confidence}.py, T/services/test_si_{detection,cadence,confidence}.py` | Check six frequencies, drift, changes, gaps, insufficient history, competing kinds and deterministic reasons. |
| SI-02E | `B/push/{worker,retry}.py, T/services/test_push_{worker,retry,claims}.py` | Force stale claims, timeouts, rate limits, expiry, revocation and retry exhaustion. Use an injected callable for time without importing reporting. |
| SI-03A | `T/si_eval/` | Run development CLI and metric regression tests. Record baseline, configuration and future-event invariance. |
| SI-03B | `B/subscriptions/{reconcile,decisions,lineage,lifecycle}.py, T/services/test_si_{reconcile,decisions,lineage,lifecycle}.py` | Verify idempotence, price/card changes, disappearing evidence, preserved overrides, split/merge conflicts and late recovery. |
| SI-03C | `M, 0013_reports.py, B/reporting/{models,store}.py, T/migrations/test_reports.py` | Verify revision uniqueness, immutable payloads, owner constraints, replay and slot persistence through restart. |
| SI-03D | `B/reporting/{aggregate,generate,refunds,changes}.py, T/services/test_si_{aggregate,generate,refunds,changes}.py` | Assert exact totals, bounded forecast, comparable windows, prior-report changes, stale sources and later corrections without changing prior snapshots. |
| SI-03E | `A, B/api/subscriptions.py, B/subscriptions/schemas.py, B/{middleware,logging}.py, T/api/test_si_{subscriptions,actions,privacy}.py` | Verify paging, filters, detail and every decision, including legacy currency. Test auth, child ownership, origin, CSRF, conflicts, no-store and log redaction. |
| SI-04A | `A, B/api/reports.py, B/reporting/{schemas,requests}.py, T/api/test_si_{reports,revisions,schedule}.py` | Test private archive, concurrent replay, immutable revisions, failed-slot retry and schedule version conflicts. |
| SI-04B | `B/main.py, B/reporting/{runner,claims,loops}.py, T/services/test_si_{runner,claims,loops}.py` | Prove atomic report/outbox rollback, concurrent catch-up, fenced retries, recovery, shutdown and independent delivery failure. |
| SI-04C | `A, B/api/push.py, B/push/{schemas,registration}.py, T/api/test_push_{registration,preferences,security}.py` | Test authorization, preferences, safe health, replacement, revoke, rate limits, test queue and opening evidence. |
| SI-04D | `B/services/{plaid_gateway,plaid_client,sync_service,connection_service}.py, B/subscriptions/sync.py, F/connections/{BankConnectionCard.tsx,connections.test.tsx}, T/services/test_si_{sync,disconnect}.py` | Verify disclosure, confirmation, purge, startup seed, provenance, failed and repeated pages, post-commit generation, removal and old search, sync and aggregate behavior. |
| SI-05A | `F/{app.tsx,auth/AuthProvider.tsx,dashboard/DashboardViewToggle.tsx,dashboard/DashboardPage.tsx}, S/{Router.tsx,Dashboard.tsx,api.ts,queries.ts,subscriptions.css,dashboard.test.tsx,session.test.tsx}` | Test existing view/query return, absent modules, filters, sorting, partial, empty and error states, owner cache clearing and restore guards. |
| SI-05B | `S/details/` | Exercise evidence, pricing, every correction, confirmation of uncertain currency, duplicate resolution, split/merge and stale conflict recovery with keyboard. |
| SI-05C | `S/reports/` | Verify archive, revision links, manual generation, schedule selection, comparisons, upcoming and failed-run retry at desktop and 320 px. |
| SI-05D | `S/devices/, frontend/index.html, frontend/public/{manifest.webmanifest,sw.js,icons/}, frontend/e2e/push-registration.spec.ts` | Test install assets, user gesture, denial, expiry recovery, opt-out, device test and exact generic background display without caching. |
| SI-05E | `frontend/public/sw.js, F/{app.tsx,auth/AuthProvider.tsx,auth/LoginPage.tsx}, S/{continuation.ts,continuation.test.tsx}, frontend/e2e/push-click.spec.ts` | Verify safe focus/open, login return and logout history protection. Reject external, malformed and foreign targets. |
| SI-05F | `Makefile, .env.example, scripts/{si-readiness.mjs,si-readiness.test.mjs}, docs/examples/si-launchd.plist, D/operations.md` | Verify startup and readiness offline, disabled push, restart guidance, secure origin examples and inert service templates. |
| SI-06A | `frontend/e2e/{server.mjs,si-*.spec.ts,fixtures/si/}, T/integration/si_flow/` | Run packaged synthetic journey, verify bank through revision and fake outbox, mobile navigation and full existing regressions. |
| SI-06B | `T/integration/si_reliability/, T/performance/test_si_scale.py` | Inject lease loss, database faults, sleep, concurrent dispatch, stale banks, ambiguous send and DST. Require no duplicates and record scale timings. |
| SI-06C | Read-only | Independently test ownership, logging, secrets, payload, caching, worker navigation and deployment boundaries. Report evidence and regressions. |
| SI-06D | Read-only | Run frozen held-out scoring, compare baseline, audit misses, attribution and forecast error by scenario and cadence. |
| SI-06E | Read-only | Inspect synthetic desktop and small screen, keyboard, Safari limitations, sign-in and preferences. Record screenshots and findings. |
| SI-07A | Coordination only | Group confirmed issues by root cause. Assign each fix separate scoped ownership, tests, PR and fresh verification. Close blocking findings before acceptance. |
| SI-07B | `README.md, D/{README,architecture,setup,manual-acceptance,troubleshooting}.md` | Validate commands, diagrams, detection, evaluation, schedules, backup, origin and phone setup, known limits and all 20 manual checks. |
| SI-07C | Read-only | Rerun integrated gates on verified main, inspect synthetic behavior and issue evidence inventory per §22. Separate physical and operational status. |

## Requirement coverage and integration gates

- §§3–5 and SI-P1–P3 span SI-00A/B, SI-01A/B/D, SI-02A/D, SI-03A/B/E, SI-04D and SI-05A/B. §§6–7 and SI-P4–P5 span SI-01D, SI-02B, SI-03B/C/D and SI-04A/B/D plus SI-05C. The dashboard uses the same summary as reports.
- §§4, 8–10 and SI-P6–P7 span SI-01C, SI-02C/E, every schema and API owner, SI-04B/D and SI-05A/D/E/F. §11 spans all SI-05 UI tasks. §§12–13 and SI-P8 require all task tests plus SI-00C/D, SI-03A, SI-06A–E and SI-07A–C. §§18–22 require SI-05F and SI-07B/C plus continuous orchestrator safety and evidence checks.
- Follow §§1–2 and 14–17 for every assignment, independent head review, remediation, PR evidence and main verification. Keep one task per isolated worktree, branch and PR. Count the complete target diff. Aim for 5–12 files, split before exceeding 20 or record an approved exception including why an atomic change is safer. No shared tracking edits. Only the orchestrator releases dependent tasks after verifying merged commits and checking running branches for conflicts.
- Hosted tri-review is disabled at the user's request. Require a fresh independent local review on each changed head, targeted tests, applicable application CI and branch requirements. SI-00C is a separate addition. Verify its actual availability before citing hosted evidence. No bypass of required checks.
- Use `make check`, `make e2e`, `uv run --directory backend pytest -m performance`, migration checks with a temporary DATABASE_URL and the [offline command](evaluation.md) as applicable. Include tests for each confirmed defect. Record evidence, unresolved risks, scope exceptions and next eligible tasks in the PR and orchestrator record. Never use production data or credentials. Physical checks require separate authorization for any real push or exposure.
