# Choosing how to identify recurring charges

| Option | Accuracy and history | Explanation and privacy | Cost and operation |
| --- | --- | --- | --- |
| Local rules, selected | Assess precision and recall on held-out streams. Three or more regular observations give more support than two. Annual detection needs long history. | Show matched rows, interval drift, amount shifts and exclusions. No extra data leaves the Mac. | One versioned engine in the existing process. No vendor dependency beyond the existing cache. |
| Plaid Recurring Transactions | Merchant, category, amounts and stream status can help. A recurring outflow may be a bill. No evidence that it improves this dataset. | Provider classifications are less reproducible after a revision. Requires provider coverage for each Item. | Optional add-on with separate production access and potential recurring fees. |
| Hybrid | Could compare provider and local evidence after enough history. Disagreements and cross-card matches still need local rules. | Must retain provenance for both engines and document which wins. Provider access required. | Adds reconciliation, licensing and refresh timing dependencies. |
| Local model or external LLM | Requires representative labels, temporal validation and calibration. No measured gain here. | Local inference adds model management. External scoring would transmit sensitive descriptions. | Adds compute or usage fees, version drift and a separate failure mode. Deferred. |

[Plaid's API](https://plaid.com/docs/api/products/transactions/#transactionsrecurringget) recommends at least 180 days on initial setup and distinguishes mature streams, including an annual exception after two observations. Its [product guide](https://plaid.com/docs/transactions/) and [billing guide](https://plaid.com/docs/account/billing/) describe access and subscription billing. Do not enable the add-on, change requested history or issue refresh calls for this work.

## Evidence policy

Use the provider merchant identifier when available, then a normalized merchant or descriptor. Keep processor submerchants distinct. Compare posted dates against calendar anchors and 7 or 14 day intervals. Clamp month ends without shifting the original anchor. Permit bounded posting jitter and missed periods. Look for concurrent amount or date clusters before attributing a change to price or card migration. Treat ambiguous overlaps as review candidates. A repeated meal, transfer, payment or installment is insufficient evidence of a subscription.

Record confidence and supporting facts separately from user decisions, cadence, category and lifecycle. Labels are ordinal. Validate on the versioned synthetic cases in §12 at fixed cutoffs. Freeze the development algorithm before the independent held-out run. Report sample sizes, misses and false positives alongside rates. A high synthetic score does not establish real-world accuracy.
