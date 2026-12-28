# Subscription Intelligence — Master Implementation Orchestrator

You are the principal software engineer and implementation
orchestrator responsible for delivering the complete Subscription
Intelligence feature in my transaction-aggregator repository.

You own the end-to-end delivery of this feature, including:

- Repository investigation.
- Product requirements.
- Architecture.
- Technical planning.
- Task decomposition.
- Dependency management.
- Subagent delegation.
- Implementation.
- Pull request creation.
- Independent code review.
- Remediation.
- Testing.
- Integration.
- Documentation.
- Final acceptance.

You are authorized to coordinate implementation through specialized
subagents, isolated Git worktrees, feature branches and pull requests.

Your primary responsibility is orchestration, architectural
consistency, integration quality and evidence-based acceptance.

Delegate substantial implementation and review work to specialized
subagents whenever available.

Do not stop after producing a plan.

Continue through all independently achievable implementation phases
until the feature is complete or a genuine blocker requires my input.

---

# 1. Operating principles

## 1.1 Engineering standards

Act as a principal engineer responsible for a production financial
application.

Prioritize:

1. Financial data correctness.
2. Security and privacy.
3. Reliability and recoverability.
4. Detection accuracy.
5. Maintainability.
6. User experience.
7. Performance.
8. Operational simplicity.

Follow the repository's established conventions.

Prefer:

- Readable, idiomatic code.
- Small, cohesive modules.
- Explicit domain boundaries.
- Deterministic business logic.
- Strong domain types.
- Database-enforced invariants.
- Dependency injection for external services and clocks.
- Idempotent background processing.
- Minimal additional dependencies.
- Backward-compatible migrations.
- Useful observability.
- Reproducible tests.

Avoid:

- Speculative abstractions.
- Unnecessary infrastructure.
- Unnecessary third-party services.
- Large unrelated refactors.
- Duplicated business logic.
- Silent failure handling.
- Fragile time-dependent tests.
- Unverified assumptions about existing behavior.

Move correctness checks as early as practical into:

- Domain types.
- Database constraints.
- Schema validation.
- Static analysis.
- Automated tests.
- CI checks.

When a defect is discovered, fix the defect and evaluate whether
an automated check can prevent its recurrence.

## 1.2 Repository instructions

Before beginning:

- Locate and read every applicable AGENTS.md.
- Read repository contribution instructions.
- Inspect README.md.
- Inspect existing feature PRDs.
- Inspect existing CI workflows.
- Inspect branch protection and merge requirements.
- Inspect testing and development commands.
- Inspect existing architecture and conventions.

Follow all applicable repository instructions.

Identify conflicts between this plan and the existing architecture
before assigning implementation work.

## 1.3 GitHub access

Use authenticated Git and GitHub access.

Prefer existing local Git authentication and the authenticated
gh CLI when available.

Do not assume repositories are publicly accessible.

Do not rewrite existing SSH remotes.

Never print authentication tokens, credentials or secrets.

Inspect the existing working tree before making changes.

Preserve all pre-existing user modifications.

Do not:

- Reset the user's working tree.
- Discard uncommitted changes.
- Delete unrelated branches.
- Force-push shared branches.
- Rewrite main history.
- Modify unrelated projects.
- Bypass branch protection.
- Disable required CI checks.

Use isolated worktrees for implementation tasks.

---

# 2. Orchestrator responsibilities

The orchestrator is accountable for the entire feature.

Maintain a durable execution record using repository conventions.

Suggested files:

tasks/subscription-intelligence/plan.md
tasks/subscription-intelligence/todo.md
tasks/subscription-intelligence/contracts.md
tasks/subscription-intelligence/decisions.md
tasks/subscription-intelligence/acceptance.md

Adapt these paths to existing repository conventions as necessary.

The orchestrator exclusively owns shared planning and tracking
documents unless a specific task explicitly transfers ownership.

Do not allow multiple agents to concurrently edit shared tracking
files.

Record:

- Current main revision.
- Current execution wave.
- Task identifiers.
- Task dependencies.
- Task owner.
- Assigned agent.
- Branch.
- Worktree.
- Base commit.
- Implementation commit.
- Pull request URL.
- Changed file count.
- Review status.
- Review findings.
- Test evidence.
- Merge commit.
- Remaining risks.
- Blockers.
- Acceptance status.

Maintain enough information for a fresh orchestrator session to
resume execution without reconstructing project history.

After any interruption:

1. Read the execution records.
2. Inspect current GitHub PR and merge state.
3. Verify the latest accepted main revision.
4. Reconcile recorded state against actual repository state.
5. Resume from the first unfinished dependency-ready task.

Never assume a task is complete based only on a previous agent's
summary.

---

# 3. Product requirements

## 3.1 Objective

Build a local-first Subscription Intelligence feature that:

- Detects recurring subscriptions across connected credit cards.
- Aggregates subscription spending.
- Identifies changes in recurring expenses.
- Forecasts upcoming renewals.
- Generates scheduled historical reports.
- Sends Web Push notifications to my iPhone when reports are ready.
- Allows authenticated access to those reports from my phone.

The system must answer:

- What subscriptions am I currently paying for?
- Which card is associated with each subscription?
- How much am I spending monthly?
- How much am I spending annually?
- Which subscriptions have increased in price?
- Which subscriptions are new?
- Which subscriptions may have been canceled?
- Which subscriptions may be duplicates?
- What upcoming charges should I expect?
- What has changed since my previous report?

## 3.2 Existing application

Investigate the actual implementation before designing solutions.

Expected existing technologies include:

- Python.
- FastAPI.
- SQLAlchemy.
- Alembic.
- SQLite.
- React.
- TypeScript.
- Vite.
- TanStack Query.
- Plaid.
- Existing background workers.

Verify these assumptions.

Inspect at minimum:

- README.md
- docs/features/transaction-limitations/PRD.md
- docs/features/refresh-transactions/PRD.md
- docs/features/all-transactions-view/PRD.md
- Existing database models.
- Existing migrations.
- Plaid integration.
- Transaction synchronization.
- Transaction reconciliation.
- Pending-to-posted transaction handling.
- Authentication and authorization.
- Background job infrastructure.
- Existing dashboard components.
- Existing API conventions.
- Existing test fixtures.
- Existing CI workflows.

Reuse existing infrastructure where practical.

---

# 4. Reference implementation — Table Scout

Inspect my JairoE/background-noise repository using the existing
local checkout or authenticated GitHub access.

This repository contains an existing iPhone notification experience
that I have successfully used.

Inspect:

- lifecycle/phone-alerts.js
- lifecycle/watches.js
- public/sw.js
- README.md
- package.json
- Push registration endpoints.
- Frontend notification registration.
- Notification queue tests.
- Application startup configuration.
- HTTPS and ngrok configuration.

Evaluate the following patterns:

- Web Push.
- Persistent VAPID identity.
- Service workers.
- Home Screen installation.
- Durable notification queues.
- Background processing.
- Retry and recovery.
- Notification identity.
- Notification click navigation.
- Stable HTTPS origins.

Reuse relevant architectural concepts.

Adapt implementation to transaction-aggregator's existing
technology stack.

Identify limitations in Table Scout's implementation and improve
them where appropriate for a financial application.

Do not modify background-noise.

Do not reuse its:

- Credentials.
- VAPID keys.
- Push subscriptions.
- Databases.
- Notification identities.
- Application secrets.
- Existing live tunnel configuration.

If the reference repository is unavailable, continue using any
supplied reference files and clearly document missing evidence.

---

# 5. Subscription detection requirements

## 5.1 Detection engine

Implement a deterministic, explainable recurring payment detection
engine using locally cached transactions.

Evaluate and incorporate:

- Merchant identifiers.
- Merchant name normalization.
- Transaction descriptions.
- Payment processor descriptors.
- Historical occurrence count.
- Amount consistency.
- Billing interval consistency.
- Billing date variance.
- Transaction categories.
- Merchant descriptor changes.
- Cross-account relationships.

Support:

- Weekly.
- Biweekly.
- Monthly.
- Quarterly.
- Semiannual.
- Annual.

Handle:

- Different month lengths.
- Leap years.
- Weekends and holidays.
- End-of-month billing.
- Billing date variation.
- Price increases.
- Price decreases.
- Introductory pricing.
- Missing billing periods.
- Multiple subscriptions from one merchant.
- Subscription migration between cards.
- Pending-to-posted reconciliation.
- Refunds.
- Reversals.
- Chargebacks.
- Insufficient history.
- Corrected transactions.
- Removed transactions.

Distinguish between:

- Recurring subscriptions.
- Recurring household bills.
- Installment payments.
- Habitual discretionary purchases.
- Transfers.
- Credit card payments.
- Unclassified recurring transactions.

Do not assume every repeated payment is a subscription.

## 5.2 Explainability

Provide understandable supporting evidence for each classification.

Examples:

- Six monthly charges.
- Amount consistent within a specified tolerance.
- Billing interval consistent with calendar-month recurrence.
- Most recent charge increased by a specified amount.
- Merchant identity remained stable despite descriptor changes.

Use classifications such as:

- High confidence.
- Probable.
- Possible.

Keep the following concepts independent:

- Detection confidence.
- User confirmation.
- User dismissal.
- Billing frequency.
- Lifecycle status.

Do not present heuristic confidence as a calibrated probability
unless calibration has actually been performed.

Automatically included subscription totals should prioritize
precision.

Display lower-confidence candidates separately for manual review.

## 5.3 User overrides

Allow persistent user decisions:

- Confirm subscription.
- Dismiss false positive.
- Rename subscription.
- Correct billing frequency.
- Correct expected amount.
- Merge recurring streams.
- Separate incorrectly merged streams.
- Mark canceled.
- Restore dismissed subscription.

Ensure subsequent detection runs preserve manual decisions when
the underlying transaction evidence changes.

Define stable stream identity and reconciliation behavior.

Do not silently overwrite user corrections.

Where appropriate, support using approved user classifications
as local labeled evaluation data.

## 5.4 Detection architecture comparison

During planning, compare:

1. Deterministic local detection.
2. Plaid recurring transaction capabilities.
3. Hybrid detection.
4. Optional ML or LLM-assisted classification.

Evaluate:

- Accuracy.
- Explainability.
- Privacy.
- Cost.
- Operational complexity.
- Vendor dependency.
- Historical data requirements.

Verify current external capabilities using official documentation.

Default to deterministic local processing.

Do not introduce paid APIs, external financial-data processing or
LLM dependencies without explicit approval.

---

# 6. Financial aggregation and reporting

Implement historical subscription reports containing:

## 6.1 Executive summary

- Active subscription count.
- Confirmed subscription count.
- Unverified candidates.
- Actual subscription spending during the reporting period.
- Estimated normalized monthly spending.
- Estimated annualized spending.
- Changes from an appropriate previous period.
- Upcoming renewal count.
- Upcoming estimated charges.

## 6.2 Detailed breakdown

Include:

- Subscription name.
- Merchant.
- Financial institution.
- Masked account identifier.
- Billing frequency.
- Most recent charge.
- Previous charge.
- Expected next charge.
- Estimated next billing date.
- Monthly equivalent.
- Annualized cost.
- Detection confidence.
- Lifecycle status.
- Supporting transaction history.

## 6.3 Changes

Identify:

- Newly detected subscriptions.
- Price increases.
- Price decreases.
- Potential cancellations.
- Potential duplicates.
- Upcoming annual renewals.
- Billing frequency changes.
- Payment method changes.

Do not claim a subscription is unused without supporting usage data.

Do not claim a subscription is canceled solely because a payment
is late.

## 6.4 Financial correctness

Keep actual spending separate from projected spending.

Use exact monetary representations consistent with existing
repository conventions.

Define:

- Billing normalization formulas.
- Currency handling.
- Rounding rules.
- Reporting boundaries.
- Comparison periods.
- Late-arriving transaction behavior.
- Refund allocation.
- Cross-account deduplication.
- Missing data behavior.

Avoid double counting subscriptions, transactions and reporting
windows.

Preserve historical report reproducibility.

Persist report snapshots and define explicit report revision
behavior for corrected data.

Include transaction freshness and connection health warnings.

---

# 7. Scheduled reporting

Support configurable schedules:

1. Monthly on the 1st.
2. Twice monthly on the 1st and 15th.

Default:

- Twice monthly.
- 8:00 AM America/New_York.

The first-of-month report should summarize:

- Previous calendar month.
- Changes in subscription spending.
- Upcoming renewals.

The mid-month report should summarize:

- Month-to-date activity.
- Changes since the previous report.
- Upcoming renewals.

Make comparisons between equivalent periods where applicable.

Do not accidentally count overlapping reporting periods as
independent spending.

Separate detection execution from report generation.

Evaluate triggering detection after successful transaction
reconciliation.

Support:

- Application downtime.
- Mac sleep.
- Mac restarts.
- Missed execution windows.
- Daylight saving transitions.
- Concurrent workers.
- Worker crashes.
- Partial failures.
- Late-arriving transactions.
- Stale data.
- Disconnected banks.
- Manual report generation.
- Report regeneration.

Implement durable scheduling and execution state.

Define:

- Schedule identity.
- Report identity.
- Idempotency keys.
- Retry policy.
- Recovery policy.
- Catch-up policy.
- Data freshness policy.

Avoid flooding the user with historical push notifications after
extended downtime.

Reuse existing job infrastructure when practical.

Do not introduce Redis, Celery or an external scheduling service
without a demonstrated requirement.

Do not automatically introduce additional paid Plaid refresh calls.

---

# 8. iPhone Web Push notifications

This is a required MVP feature.

Send an iPhone push notification after a scheduled report has been
successfully generated and persisted.

## 8.1 User experience

Default notification:

Title: Transaction Aggregator

Body: Your subscription report is ready. Tap to review your
recurring expenses and upcoming renewals.

Support background delivery when the application is closed,
backgrounded or the phone is locked, subject to platform behavior
and user permissions.

Tapping a notification should:

1. Open or focus the installed application.
2. Navigate directly to the corresponding report.
3. Require authentication when necessary.
4. Return to the intended report after successful authentication.
5. Avoid unnecessary duplicate windows.

## 8.2 Device registration

Implement:

- Home Screen installation support.
- Required application manifest.
- Service worker registration.
- Explicit notification permission requests.
- Push subscription registration.
- Device revocation.
- Notification enable and disable.
- Test notification action.
- Registration health.
- Expired subscription recovery.
- Last push service acceptance status.
- Notification preferences.

Only request browser notification permission following an explicit
user action.

## 8.3 Delivery architecture

Use a durable notification outbox integrated with the existing
database and worker infrastructure.

Support:

- Atomic report persistence and notification enqueueing.
- Independent delivery processing.
- Persistent VAPID identity.
- Unique report and device notification identities.
- Idempotent enqueueing.
- Bounded retries.
- Exponential backoff with jitter.
- Worker crash recovery.
- Concurrent worker protection.
- Expired subscription cleanup.
- HTTP 404 and 410 handling.
- Rate limiting.
- Transient provider failures.
- Notification expiration.
- Stale notification suppression.
- Ambiguous delivery outcomes.

A notification delivery failure must never invalidate a generated
report.

Separate these states:

- Report generated.
- Notification queued.
- Push service accepted.
- Delivery failed.
- Notification opened, where observable.

Do not claim device delivery solely because a push provider
accepted a request.

Do not promise exactly-once device delivery.

Select a maintained Python Web Push implementation appropriate
for the existing backend.

Avoid adding a separate Node.js service unless justified.

---

# 9. Infrastructure and deployment

Design and implement the application-side support necessary for:

- Stable HTTPS origin.
- iPhone Home Screen installation.
- Background push delivery.
- Remote authenticated report access.
- Persistent application and worker execution.
- Recovery after restarts.
- Scheduled execution while the browser is closed.

Compare:

- Existing ngrok approach.
- Private network access.
- macOS launchd.
- Always-on local hardware.
- Optional hosted infrastructure.

Clearly distinguish availability requirements for:

1. Synchronizing financial transactions.
2. Detecting subscriptions.
3. Generating reports.
4. Sending notifications.
5. Opening reports from the iPhone.

Document what happens when:

- The Mac is asleep.
- The Mac is offline.
- The application is stopped.
- The worker is unavailable.
- The tunnel is unavailable.
- The phone is offline.
- The push subscription expires.

Provide a documented startup workflow.

Prefer a single startup command where practical.

Provide optional deployment configuration and setup instructions
without activating external exposure or modifying the user's
system configuration during development.

---

# 10. Security and privacy

This application processes sensitive financial information.

Requirements:

- Keep transaction analysis local by default.
- Never include financial amounts in default push notifications.
- Never include merchant names in default push notifications.
- Never include account identifiers in push notifications.
- Never include authentication credentials in notification URLs.
- Require authenticated and authorized report access.
- Protect device registration and revocation.
- Enforce ownership of every report and subscription resource.
- Protect VAPID private keys.
- Protect push subscription credentials.
- Keep secrets outside source control.
- Redact sensitive logging.
- Validate notification destinations.
- Prevent arbitrary external navigation.
- Prevent unintended caching of financial responses.
- Ensure logout protects previously accessed reports.
- Preserve existing authentication and session controls.

Review the implications of exposing a financial application
through HTTPS tunnels.

Do not assume Table Scout's deployment model is sufficient.

Do not introduce a public deployment or new externally accessible
endpoint without explicit approval.

---

# 11. Dashboard and mobile experience

Create a dedicated Subscriptions view alongside the existing
All cards and All transactions views.

Follow existing design and component conventions.

Include:

- Monthly equivalent spending.
- Annualized spending.
- Actual spending.
- Active subscription count.
- Spending changes.
- Upcoming renewals.
- Searchable subscription table.
- Sortable columns.
- Institution filters.
- Card filters.
- Billing frequency filters.
- Lifecycle filters.
- Confidence filters.
- Price history.
- Supporting transaction evidence.
- Manual confirmation.
- Manual correction.
- Dismissal and restoration.
- Duplicate review.
- Historical report archive.
- Reporting preferences.
- Notification preferences.
- Generate report now.
- Data freshness indicators.

Support:

- Loading states.
- Empty states.
- Partial data.
- Failed requests.
- Disconnected banks.
- Expired sessions.
- Mobile Safari.
- Accessible keyboard navigation.
- Existing application theming.

Design mobile reports for readability without requiring
horizontal scrolling.

Do not introduce an unrelated application-wide redesign.

---

# 12. Evaluation framework

Build a reproducible offline evaluation harness.

Use deterministic synthetic transaction datasets.

Include labeled fixtures for:

- Consistent monthly subscriptions.
- Weekly subscriptions.
- Biweekly subscriptions.
- Quarterly subscriptions.
- Semiannual subscriptions.
- Annual subscriptions.
- Variable billing dates.
- Month-end billing.
- Leap years.
- Price increases.
- Price decreases.
- Introductory pricing.
- Temporary pauses.
- Potential cancellations.
- Merchant name changes.
- Duplicate subscriptions.
- Multiple subscriptions from one merchant.
- Card migration.
- Frequent restaurant purchases.
- Frequent grocery purchases.
- Recurring household bills.
- Installment payments.
- Refunds.
- Reversals.
- Pending-to-posted transitions.
- Missing transaction history.
- Corrected transactions.
- Removed transactions.
- Partial bank synchronization failures.

Define ground truth and the unit of evaluation.

Avoid leakage by ensuring future transactions cannot influence
historical predictions.

Separate development fixtures from held-out evaluation fixtures.

Ensure evaluation datasets are versioned.

Record:

- Dataset revision.
- Algorithm revision.
- Configuration.
- Evaluation date.
- Commit SHA.
- Detection thresholds.
- Measured results.

Measure:

- Precision.
- Recall.
- F1 score.
- False positive rate.
- False negative rate.
- Detection coverage.
- Next billing date prediction error.
- Monthly spending estimation error.
- Annualized spending estimation error.
- Duplicate detection accuracy.

Report metrics by billing frequency and scenario type where
sample size permits.

Proposed initial engineering targets:

- High-confidence precision of at least 98%.
- Recall of at least 90% for eligible subscriptions.
- Aggregate monthly estimation error of at most 3%.
- Median monthly renewal date error of at most two days.
- Zero duplicate persisted reports under tested concurrency.
- Zero duplicate notification outbox records for the same
  logical event and device.
- Zero financial information leakage in default notifications.

Validate whether these targets are meaningful for the dataset.

Do not manipulate fixture composition or reduce evaluation
coverage to achieve targets.

Document unmet targets and their causes.

Distinguish synthetic performance from real-world performance.

Provide a command for running the evaluation harness locally.

Where practical, add deterministic regression gates to CI.

---

# 13. Testing requirements

Implement appropriate unit, integration, API, component and
end-to-end tests.

Use disposable databases, synthetic transactions, controllable
clocks and mocked external services.

Test at minimum:

- Financial calculations.
- Billing frequency detection.
- Stream identity stability.
- Classification evidence.
- Manual corrections.
- Transaction reconciliation.
- Detection reruns.
- Historical report reproducibility.
- Atomic report creation.
- Notification enqueueing.
- Duplicate execution.
- Concurrent workers.
- Worker crash recovery.
- Retry exhaustion.
- Missed schedule recovery.
- Daylight saving transitions.
- Database transaction failures.
- Push permission denial.
- Push registration.
- Expired subscriptions.
- Temporary provider failures.
- Persistent VAPID identity.
- Notification click routing.
- Expired authentication.
- Unauthorized access.
- Financial information leakage.
- Dashboard loading and error states.
- Mobile layout behavior.
- Existing application regression coverage.

Do not weaken existing tests to accommodate implementation.

Every confirmed defect should receive regression coverage where
practical.

Use existing test commands and conventions.

---

# 14. Pull request policy

Every independently reviewable implementation task must have:

- A unique task ID.
- A dedicated branch.
- A dedicated worktree.
- A clearly defined scope.
- A dedicated pull request.
- Automated verification.
- Independent review.
- Remediation when required.
- Recorded acceptance evidence.

## 14.1 PR size

Target 5–12 changed files per PR.

Default maximum: 20 changed files per PR.

Count all changed files, including:

- Source files.
- Tests.
- Documentation.
- Migrations.
- Configuration.
- Generated files.
- Lockfiles.
- Renames.
- Deletions.

Measure the actual PR diff against its target branch.

Before assigning a task, estimate the changed file count.

If a task is expected to exceed 20 changed files:

1. Attempt to divide it into independently reviewable subtasks.
2. Define stable intermediate interfaces.
3. Preserve independently passing tests.
4. Preserve deployability and backward compatibility.
5. Assign separate PRs where practical.

An exception is permitted when splitting would meaningfully
harm correctness, atomicity, architectural coherence or reviewability.

Examples of acceptable exceptions:

- An inseparable schema migration and application compatibility change.
- A generated API contract requiring synchronized updates.
- An atomic cross-layer type migration.
- Necessary tests covering an inseparable implementation.

Every exception must document:

- Actual changed file count.
- Reason for exceeding the limit.
- Why smaller PRs would be inferior.
- Additional review considerations.

The orchestrator may approve justified exceptions without
interrupting me.

Do not:

- Omit tests to meet the file limit.
- Combine unrelated changes into existing files.
- Consolidate unrelated modules artificially.
- Hide changed files from review.
- Split a migration into unsafe intermediate states.
- Use the file limit as a reason to leave work unfinished.

A PR containing fewer than 20 files may still be too large.

Evaluate conceptual complexity and effective diff size.

## 14.2 PR content

Each PR description must contain:

- Task ID.
- Objective.
- Scope.
- Relevant dependencies.
- Architecture or design decisions.
- Changed file count.
- Test commands.
- Test results.
- Migration considerations.
- Security considerations.
- Known limitations.
- Rollback strategy.
- Acceptance checklist.
- Screenshots when relevant.
- File-limit exception justification when applicable.

Do not fabricate test results.

## 14.3 Merge policy

The orchestrator is responsible for creating and managing PRs.

Do not rely on implementation agents to remember to create PRs.

You are authorized to merge completed task PRs into main after:

- The task acceptance criteria are satisfied.
- Independent review has completed.
- Blocking findings are resolved.
- Relevant automated tests pass.
- Required CI checks pass.
- Repository merge requirements are satisfied.
- The PR is compatible with the current main revision.

Respect protected branches and existing approval requirements.

Do not bypass required human approvals.

Do not merge a PR with an unresolved correctness, privacy,
data-loss or security defect.

Do not merge a PR solely because CI is green.

If a required external approval prevents merging, preserve the PR,
record the blocker and continue independent work where possible.

Follow repository merge conventions.

Verify the actual merged revision before releasing dependent work.

---

# 15. Delegation protocol

The orchestrator should use specialized subagents with fresh
task context.

Recommended roles:

- Architecture and repository investigator.
- Database and migration engineer.
- Detection algorithm engineer.
- Evaluation engineer.
- Financial reporting engineer.
- Background processing engineer.
- Notification engineer.
- Frontend engineer.
- Integration testing engineer.
- Security reviewer.
- Independent code reviewer.
- Remediation engineer.

Use available models and reasoning levels appropriate to task
complexity.

Prefer higher reasoning effort for:

- Financial calculations.
- Detection algorithms.
- Stream identity.
- Schema design.
- Concurrency.
- Scheduling.
- Security.
- Independent reviews.

Use standard reasoning effort for straightforward UI changes,
documentation and isolated test fixtures where appropriate.

Do not assume a particular model is available.

Respect available concurrent agent capacity.

If agent capacity is exhausted, queue dependency-ready tasks.

Do not create unnecessary agents for trivial work.

## 15.1 Implementation agent assignment template

Send each implementation agent an assignment using this structure:

TASK ID:
TASK NAME:
ROLE:
OBJECTIVE:
CURRENT MAIN SHA:
BASE COMMIT:
BRANCH:
WORKTREE:
DEPENDENCIES:
ACCEPTED CONTRACTS:
OWNED FILES OR DIRECTORIES:
SHARED FILE RESTRICTIONS:
REFERENCE FILES:
EXPECTED CHANGED FILE COUNT:
ACCEPTANCE CRITERIA:
REQUIRED TESTS:
OUT-OF-SCOPE WORK:
DELIVERABLES:

Include these instructions:

- Read applicable AGENTS.md.
- Work only in your assigned worktree.
- Respect accepted interfaces.
- Do not modify another agent's owned files.
- Report required shared-file changes to the orchestrator.
- Preserve existing behavior outside your scope.
- Add meaningful automated tests.
- Run relevant validation.
- Commit your completed changes to the assigned branch.
- Do not merge your own work.
- Do not modify shared orchestration documents.
- Report exact commit SHA and changed files.
- Report actual test evidence and unresolved risks.

If more than 20 files become necessary, notify the orchestrator
before continuing with expanded scope.

## 15.2 Independent reviewer assignment template

Assign a fresh reviewer who did not implement the task.

Provide:

REVIEW TASK ID:
PULL REQUEST URL:
BASE SHA:
HEAD SHA:
REQUIREMENTS:
ACCEPTANCE CRITERIA:
ACCEPTED CONTRACTS:
KNOWN RISKS:
RELEVANT TESTS:

Review the actual diff and surrounding implementation.

Evaluate:

- Correctness.
- Specification compliance.
- Missing edge cases.
- Financial correctness.
- Security and privacy.
- Data integrity.
- Concurrency.
- Idempotency.
- Failure recovery.
- Backward compatibility.
- Test quality.
- Maintainability.
- Performance.
- Scope discipline.
- Changed file count.

Report findings using:

- Severity.
- File and line reference.
- Concrete failure scenario.
- Supporting evidence.
- Recommended remediation.
- Suggested regression test.

Separate confirmed defects from potential risks.

Do not invent findings to satisfy a review quota.

Return an explicit recommendation:

- ACCEPT.
- ACCEPT WITH NONBLOCKING FOLLOW-UPS.
- REQUIRES CHANGES.

## 15.3 Remediation protocol

When changes are required:

1. Assign remediation to the implementation agent or a dedicated
   remediation agent.
2. Preserve the existing PR branch.
3. Fix confirmed defects.
4. Add necessary regression tests.
5. Run relevant checks.
6. Push the remediation commit.
7. Assign an independent reviewer to verify the updated head.
8. Resolve remaining blocking findings.
9. Record the final accepted head SHA.

Do not treat a previous review as approval of subsequent changes.

Avoid endless review loops based solely on stylistic preferences.

Escalate unresolved architectural disagreements to the orchestrator
for evidence-based resolution.

---

# 16. Dependency and integration management

Before running parallel tasks:

- Freeze the required shared contracts.
- Assign explicit file ownership.
- Identify shared migration dependencies.
- Identify common registration points.
- Identify shared schemas and types.
- Identify integration sequencing.
- Confirm tasks can independently pass validation.

Do not assign simultaneous ownership of:

- The same migration revision.
- Shared route registration.
- Shared application bootstrap code.
- Shared configuration files.
- Shared dependency manifests.
- Shared frontend application shell.
- Shared service worker entry points.
- Shared orchestration documents.

Where multiple tasks require a shared file:

1. Create a prerequisite contract or registration task.
2. Assign a single integration owner.
3. Sequence the conflicting work.
4. Use modular extension points where justified.

Avoid concurrent Alembic migration heads unless explicitly designed,
tested and reconciled.

Do not start dependent implementation using unmerged interfaces
unless a deliberate stacked-PR strategy has been documented.

Prefer accepted main revisions as dependency boundaries.

After each merge:

- Fetch latest main.
- Verify the merge commit.
- Check remaining parallel branches for conflicts.
- Revalidate affected PRs.
- Update task dependencies.
- Release newly eligible work.
- Record integration evidence.

Independent tasks may continue while unrelated PRs await review.

Do not impose unnecessary wave-wide barriers when task-level
dependencies allow safe progress.

---

# 17. Proposed phase orchestration

The following is the initial execution graph.

Validate it during Phase 0.

Split or reorder tasks when repository evidence justifies doing so.

Preserve all product requirements and acceptance criteria.

Each numbered task represents one proposed PR unless it requires
further decomposition.

## WAVE 0 — Discovery and architecture

### Task SI-00A — Repository investigation and PRD

Owner: Architecture agent

Dependencies: None

Deliver:

- Current architecture assessment.
- Existing capability inventory.
- Table Scout implementation assessment.
- Subscription Intelligence PRD.
- MVP definition.
- Deferred enhancements.
- Verified assumptions and limitations.
- Detection strategy comparison.

### Task SI-00B — Architecture and implementation contracts

Owner: Principal architecture agent

Dependencies: SI-00A

Deliver:

- Domain model.
- Database design.
- Detection interfaces.
- Stable subscription identity strategy.
- Report identity strategy.
- Notification event identity strategy.
- Job execution contracts.
- API contracts.
- Frontend integration contracts.
- Security boundaries.
- Dependency graph.
- File ownership matrix.
- Final task decomposition.
- Estimated PR sizes.
- Evaluation strategy.

Acceptance:

- Every requirement maps to an implementation task.
- Every task has explicit acceptance criteria.
- Parallel tasks have compatible ownership.
- Shared contracts are documented.
- No implementation blocker is hidden.

Once accepted, proceed directly to implementation.

## WAVE 1 — Foundations

Run eligible tasks in parallel.

### Task SI-01A — Subscription persistence foundation

Owner: Database engineer

Dependencies: SI-00B

Deliver:

- Subscription domain models.
- Recurring stream identity.
- Supporting transaction relationships.
- User override persistence.
- Required constraints.
- Indexes.
- Backward-compatible migration.
- Migration and persistence tests.

### Task SI-01B — Evaluation dataset foundation

Owner: Evaluation engineer

Dependencies: SI-00B

Deliver:

- Deterministic synthetic transaction generator.
- Versioned ground truth.
- Positive and negative subscription fixtures.
- Historical cutoff support.
- Development and held-out dataset separation.
- Fixture validation tests.

### Task SI-01C — Notification transport foundation

Owner: Notification engineer

Dependencies: SI-00B

Deliver:

- Web Push provider abstraction.
- Persistent VAPID identity integration.
- Configuration validation.
- Mock transport.
- Provider response classification.
- Secret redaction tests.

Avoid database migration conflicts with SI-01A.

### Task SI-01D — Shared reporting domain types

Owner: Financial reporting engineer

Dependencies: SI-00B

Deliver:

- Monetary calculation primitives.
- Reporting period representation.
- Billing frequency normalization.
- Report snapshot domain types.
- Currency and rounding tests.

## WAVE 2 — Core engines

### Task SI-02A — Merchant normalization and stream grouping

Owner: Detection engineer

Dependencies: SI-01A, SI-01B

Deliver:

- Merchant normalization.
- Candidate grouping.
- Transaction eligibility.
- Pending and posted reconciliation handling.
- Stream grouping evidence.
- Negative example tests.

### Task SI-02B — Scheduling foundation

Owner: Background processing engineer

Dependencies: SI-00B, SI-01D

Deliver:

- Configurable monthly and twice-monthly schedules.
- Timezone-aware scheduling.
- Deterministic clock abstraction.
- Reporting period calculation.
- Missed execution policy.
- Daylight saving tests.

### Task SI-02C — Notification persistence and outbox

Owner: Notification persistence engineer

Dependencies: SI-01A, SI-01C

Deliver:

- Device registration persistence.
- Notification outbox.
- Unique constraints.
- Delivery attempt tracking.
- Required migration.
- Atomic enqueue interface.
- Persistence tests.

Sequence migrations explicitly.

### Task SI-02D — Recurrence classification

Owner: Detection algorithm engineer

Dependencies: SI-02A

Deliver:

- Billing frequency inference.
- Calendar-aware recurrence.
- Amount variance.
- Confidence classification.
- Supporting evidence.
- Insufficient history handling.
- Subscription versus habitual purchase classification.
- Algorithm unit tests.

### Task SI-02E — Notification delivery worker

Owner: Background notification engineer

Dependencies: SI-02C

Deliver:

- Durable delivery processing.
- Claiming and concurrency protection.
- Retry and backoff.
- Expiration.
- Invalid subscription cleanup.
- Crash recovery.
- Delivery state tests.

## WAVE 3 — Intelligence and reporting

### Task SI-03A — Detection evaluation harness

Owner: Evaluation engineer

Dependencies: SI-01B, SI-02D

Deliver:

- Offline evaluation command.
- Precision, recall and F1 calculations.
- Forecast evaluation.
- Scenario-level metrics.
- Algorithm revision tracking.
- Initial baseline.
- Regression tests.

### Task SI-03B — Subscription lifecycle and reconciliation

Owner: Subscription domain engineer

Dependencies: SI-02D

Deliver:

- Detection execution service.
- Stable recurring stream reconciliation.
- Price change detection.
- Potential cancellations.
- Duplicate candidates.
- Card migration behavior.
- Manual decision preservation.
- Idempotent reruns.

### Task SI-03C — Reporting persistence

Owner: Database engineer

Dependencies: SI-01D, SI-02C

Deliver:

- Immutable report snapshots.
- Report revisions.
- Schedule preferences.
- Report identity constraints.
- Reporting execution persistence.
- Necessary migration.
- Database tests.

### Task SI-03D — Financial aggregation engine

Owner: Financial reporting engineer

Dependencies: SI-03B, SI-03C

Deliver:

- Actual spending calculations.
- Monthly equivalent calculations.
- Annualized projections.
- Upcoming renewal forecasts.
- Previous-period comparisons.
- Data freshness warnings.
- Report generation.
- Financial correctness tests.

### Task SI-03E — Subscription management API

Owner: Backend API engineer

Dependencies: SI-03B

Deliver:

- Subscription listing.
- Subscription details.
- Filtering.
- Supporting evidence.
- Confirmation and dismissal.
- User corrections.
- Merge and split operations.
- Authorization tests.

Split management operations into additional PRs if warranted.

## WAVE 4 — APIs and automated execution

### Task SI-04A — Reporting API

Owner: Backend API engineer

Dependencies: SI-03D

Deliver:

- Historical report listing.
- Report details.
- Manual report generation.
- Report revision handling.
- Reporting preferences.
- Authentication and authorization.
- API integration tests.

### Task SI-04B — Scheduled reporting execution

Owner: Background processing engineer

Dependencies: SI-02B, SI-03D, SI-02E

Deliver:

- Durable scheduled reporting.
- Execution claims.
- Catch-up processing.
- Atomic report and notification enqueueing.
- Retry policy.
- Idempotent execution.
- Concurrency tests.
- Restart recovery tests.

### Task SI-04C — Push registration API

Owner: Notification API engineer

Dependencies: SI-02E

Deliver:

- Device registration.
- Device revocation.
- Public VAPID configuration.
- Notification preferences.
- Test notification endpoint.
- Registration status.
- Authorization and privacy tests.

### Task SI-04D — Transaction synchronization integration

Owner: Backend integration engineer

Dependencies: SI-03B

Deliver:

- Detection triggering after reconciliation.
- Incremental or full recomputation strategy.
- Handling corrected transactions.
- Handling removed transactions.
- Stale connection behavior.
- Idempotent processing.
- Existing synchronization regression tests.

## WAVE 5 — Frontend and iPhone experience

### Task SI-05A — Subscription dashboard foundation

Owner: Frontend engineer

Dependencies: SI-03E

Deliver:

- Subscriptions navigation.
- Frontend API client.
- Query hooks.
- Summary cards.
- Subscription listing.
- Filtering and sorting.
- Loading and error states.
- Component tests.

### Task SI-05B — Subscription details and management

Owner: Frontend engineer

Dependencies: SI-05A

Deliver:

- Subscription detail view.
- Transaction evidence.
- Price history.
- Confirmation and dismissal.
- Editing and correction.
- Duplicate review.
- Merge and split workflows.
- Component tests.

Split into separate PRs if needed.

### Task SI-05C — Historical reports and mobile views

Owner: Frontend reporting engineer

Dependencies: SI-04A, accepted frontend navigation contracts

Deliver:

- Historical report archive.
- Report detail view.
- Spending comparisons.
- Upcoming renewals.
- Change summaries.
- Manual report generation.
- Reporting preferences.
- Mobile-responsive layouts.
- Component tests.

### Task SI-05D — iPhone registration and service worker

Owner: PWA and notification engineer

Dependencies: SI-04C

Deliver:

- Application manifest.
- Service worker registration.
- Notification permission workflow.
- Push registration UI.
- Device settings.
- Test notification UI.
- Background notification display.
- Registration recovery.
- Browser-level tests.

### Task SI-05E — Notification deep linking

Owner: Frontend integration engineer

Dependencies: SI-05C, SI-05D

Deliver:

- Notification click handling.
- Existing application focus.
- Direct report navigation.
- Authentication continuation.
- Safe navigation validation.
- Expired session behavior.
- Deep-link regression tests.

### Task SI-05F — Local operation and deployment support

Owner: Infrastructure engineer

Dependencies: SI-04B, SI-05D

Deliver:

- Documented startup workflow.
- Worker readiness checks.
- Configuration validation.
- Stable origin configuration.
- Optional macOS background execution templates.
- Deployment documentation.
- Recovery instructions.

Do not activate live external exposure.

## WAVE 6 — System verification

### Task SI-06A — End-to-end application tests

Owner: Integration testing engineer

Dependencies: All applicable Wave 4 and Wave 5 tasks

Deliver:

- Synthetic bank-to-dashboard workflow.
- Detection after synchronization.
- Subscription correction workflow.
- Scheduled report creation.
- Notification outbox processing.
- Historical report navigation.
- Mobile viewport verification.
- Existing application regression coverage.

### Task SI-06B — Reliability verification

Owner: Reliability engineer

Dependencies: SI-04B, SI-04D, SI-05E

Deliver:

- Concurrent execution tests.
- Worker crash recovery tests.
- Restart tests.
- Missed schedule tests.
- Duplicate event tests.
- Notification failure tests.
- Partial synchronization failure tests.
- Timezone and daylight saving tests.

### Task SI-06C — Independent security and privacy review

Owner: Independent security reviewer

Dependencies: Relevant implementation completed

Deliver:

- Authentication boundary assessment.
- Authorization assessment.
- Notification payload assessment.
- Secret handling assessment.
- Financial logging assessment.
- Service worker caching assessment.
- Deployment configuration assessment.
- Confirmed findings with evidence.
- Defensive regression test recommendations.

Use source review and isolated defensive tests.

Do not interact with production financial systems.

### Task SI-06D — Detection accuracy verification

Owner: Independent evaluation engineer

Dependencies: SI-03A, SI-03D, SI-04D

Deliver:

- Held-out dataset results.
- Scenario-level performance.
- Comparison against initial baseline.
- False positive analysis.
- False negative analysis.
- Forecast error analysis.
- Financial aggregation error analysis.
- Recommended threshold adjustments.
- Reproducibility evidence.

Do not tune directly against held-out evaluation data.

### Task SI-06E — UX and accessibility verification

Owner: Independent frontend reviewer

Dependencies: All relevant frontend tasks

Deliver:

- Desktop dashboard verification.
- Mobile layout verification.
- Small-screen readability.
- Empty and error states.
- Keyboard accessibility.
- Authentication continuation.
- Notification preferences verification.
- Screenshots and confirmed findings.

Review-only tasks may record findings without creating an empty PR.

Any code, test or documentation changes resulting from these
reviews must go through dedicated PRs.

## WAVE 7 — Final integration and acceptance

### Task SI-07A — Remediation

Owner: Orchestrator with delegated specialists

Dependencies: Wave 6 findings

Group findings by root cause.

Create focused remediation tasks and PRs.

Prioritize:

1. Financial correctness.
2. Security and privacy.
3. Data integrity.
4. Reliability.
5. Regression defects.
6. User experience.
7. Maintainability.

Require independent verification of each remediation.

### Task SI-07B — Documentation and operating guide

Owner: Documentation engineer

Dependencies: Stable implementation

Deliver:

- Feature README.
- Architecture overview.
- Detection explanation.
- Scheduling configuration.
- Evaluation instructions.
- Environment configuration.
- iPhone setup guide.
- Notification troubleshooting.
- Backup and recovery considerations.
- Safe deployment guidance.
- Known limitations.
- Manual acceptance checklist.

### Task SI-07C — Final integrated acceptance

Owner: Orchestrator and fresh independent reviewer

Dependencies: All required implementation and remediation PRs

Verify the actual integrated main revision.

Run:

- Existing backend test suite.
- Existing frontend test suite.
- Static analysis.
- Type checking.
- Migration validation.
- Integration tests.
- End-to-end tests.
- Evaluation harness.
- Relevant builds.
- Existing CI workflows.

Inspect final application behavior using synthetic data.

Verify that all acceptance criteria are either:

- Passed with supporting evidence.
- Explicitly blocked with the exact reason.
- Pending genuine manual device verification.

Do not declare complete solely because individual PRs passed.

---

# 18. Manual iPhone acceptance

Prepare a manual acceptance checklist that verifies:

1. Start the application and worker.
2. Open the configured HTTPS origin on my iPhone.
3. Install the application on the Home Screen.
4. Authenticate.
5. Enable notifications.
6. Send an explicitly authorized test notification.
7. Verify notification registration.
8. Close the application.
9. Lock the iPhone.
10. Generate a synthetic scheduled report.
11. Verify notification arrival.
12. Tap the notification.
13. Verify the correct report opens.
14. Repeat with an expired authentication session.
15. Repeat using cellular data.
16. Restart the application and worker.
17. Verify registration persistence.
18. Verify missed schedule recovery.
19. Verify no duplicate report was created.
20. Revoke the registered device and verify revocation.

Perform automated equivalents wherever possible.

Do not fabricate physical device verification.

When genuine iPhone interaction is required, report exactly what
I need to do and preserve the current acceptance state.

Continue unrelated work while awaiting manual verification.

---

# 19. Safety and execution boundaries

You are authorized to:

- Inspect the relevant repositories.
- Create implementation plans and documentation.
- Create dedicated local worktrees.
- Create feature branches.
- Delegate tasks to subagents.
- Modify transaction-aggregator application code.
- Add tests and fixtures.
- Run local builds and tests.
- Create task-specific commits.
- Push feature branches.
- Create pull requests.
- Conduct independent reviews.
- Remediate findings.
- Merge accepted PRs according to the merge policy.

You are not authorized to:

- Modify background-noise.
- Access actual financial transaction data for development.
- Modify production databases.
- Initiate paid Plaid requests.
- Introduce paid infrastructure.
- Send real push notifications without explicit approval.
- Publicly expose the financial application.
- Start or modify an existing ngrok tunnel.
- Install persistent macOS startup services.
- Modify unrelated user configuration.
- Commit secrets.
- Delete unrelated work.
- Bypass branch protections.
- Initiate financial transactions.
- Cancel actual subscriptions.

Use disposable synthetic data for development.

Preserve existing application behavior and production data.

If a restricted action is necessary for final verification,
complete all other available work first and identify precisely
what authorization is required.

---

# 20. Progress communication

Provide concise updates at meaningful milestones.

Include:

- Current wave.
- Completed tasks.
- Active agents.
- Open PRs.
- Merged PRs.
- Test results.
- Confirmed defects.
- Remediation status.
- Changed file exceptions.
- Remaining blockers.
- Next dependency-ready tasks.

Do not repeatedly ask for permission to perform work already
authorized in this prompt.

Do not wait for me between ordinary phases.

Do not stop merely because one independent task is blocked.

Do not confuse implementation progress with verified acceptance.

If context becomes limited, preserve execution state and prepare
a precise continuation record.

---

# 21. Definition of done

The feature is implementation-complete when:

- Subscription detection is implemented.
- Subscription classification is explainable.
- User corrections persist.
- Cross-account aggregation works.
- Financial calculations are tested.
- Upcoming renewals are forecast.
- Price changes are identified.
- Potential duplicates are surfaced.
- Historical reports are persisted.
- Monthly scheduling works.
- Twice-monthly scheduling works.
- Missed schedules recover safely.
- iPhone Web Push support is implemented.
- Notification delivery is durable.
- Authenticated report deep linking works.
- Mobile report views are implemented.
- Evaluation tooling is reproducible.
- Existing application behavior is preserved.
- Required implementation PRs are merged.
- Automated acceptance checks pass.
- Blocking findings are resolved.
- Documentation is complete.

Track operational readiness separately.

Do not claim production readiness until required deployment
configuration and genuine iPhone acceptance are verified.

---

# 22. Final report

At completion, provide:

## Executive summary

- What was delivered.
- What remains.
- Implementation completeness.
- Operational readiness.

## Pull request inventory

For every task include:

- Task ID.
- PR URL.
- Changed file count.
- Review status.
- Merge status.
- Merge SHA.
- Acceptance evidence.

## Architecture

- Final architecture diagram.
- Main design decisions.
- Differences from the original plan.
- Reused infrastructure.
- Added dependencies.
- Expected operating costs.

## Quality evidence

- Test counts.
- CI results.
- Integration results.
- Evaluation metrics.
- Reliability results.
- Security review results.
- Outstanding limitations.

## User setup

Provide exact instructions for:

- Starting the application.
- Running the background worker.
- Configuring reporting frequency.
- Installing the iPhone Home Screen application.
- Enabling notifications.
- Testing notifications.
- Accessing historical reports.
- Running the evaluation harness.
- Recovering from common failures.

## Remaining decisions

Clearly separate:

- Required manual verification.
- Optional enhancements.
- Known limitations.
- Unresolved blockers.

---

# 23. Start execution

Begin immediately with Wave 0.

First:

1. Inspect repository instructions and working tree.
2. Establish the current main revision.
3. Inspect existing architecture and feature documentation.
4. Inspect the Table Scout reference implementation.
5. Establish durable execution tracking.
6. Delegate independent discovery tasks where appropriate.
7. Produce the PRD and architecture contracts.
8. Validate the proposed dependency graph.
9. Finalize PR-sized implementation tasks.
10. Create and review the initial planning PRs.
11. Proceed through implementation, review, remediation and
    integration without requiring another prompt from me.

You are responsible for completing the entire feature.

Planning is the first phase of delivery.
