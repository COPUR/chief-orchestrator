# PLT-221 — Economics Ledger: CI, Agent and Inference Budgets Measured Per Card

- **Card:** `PLT-221`
- **Family:** `PLT`
- **Traceability:** `UC-PLT-105` / `PLT-FS-56` / `PLT-F150` (`UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-221`)
- **Workflow ID Pattern:** `/plt/agent-economics/per-card-budget-ledger/mvp-1/record-card-economics/v01/record-dispatch-ledger`
- **Gherkin Specs:** `features/backlog/plt_221.feature`, `tests/acceptance/features/plt/156_per_card_economics_ledger.feature`

## 1. Provider-Agnostic Per-Dispatch Ledger and Per-Card Rollups

1. **Append-Only Hash-Chained Ledger (`AppendOnlyEconomicsLedgerStore`):** Stores one idempotent record per `dispatch_id` capturing `role`, `band` (`S1`..`S4`), role-configured `model_alias` (strictly provider-agnostic), `effort`, `duration_seconds`, `attempt_number`, `review_rounds`, `first_pass`, `ci_runs`, and `pushes`.
2. **Exact Token Telemetry vs `"not reported"`:** Stores `input`, `output`, `cached`, and `total` tokens when reported by the adapter, and the literal string `"not reported"` without fake estimates whenever an adapter omits token telemetry.

## 2. Deterministic Budget Evaluation, Deduplicated Breach Alerts, Nightly Summary, and Fail-Open Isolation

- **Budget Evaluation & Deduplicated Card Alert:** Evaluates per-card rolled-up metrics against configured caps (`PUSH_CAP_BREACHED`, `REVIEW_ROUNDS_CAP_BREACHED`, `CI_DURATION_CAP_BREACHED`, `TOKEN_CAP_BREACHED`) with zero model calls, upserting one deduplicated marker comment (`<!-- chief-economics-breach:<CARD_KEY> -->`) on the Kaneo card.
- **Nightly Local Summary (`PerCardEconomicsLedgerWorkflow`):** Aggregates dispatches, first-pass rate, retries, review rounds, CI runs, pushes, reported tokens, `"not reported"` counts, and breached cards grouped by `(band, role)`.
- **Observability `fail-open` Isolation:** Wraps ledger writes, rollups, and comment updates in exception guards so storage or comment faults log locally and never block, delay, or fail an active card dispatch.

## 3. Twelve-Factor Configuration (`orchestrator.config.per_card_economics_ledger_env`)

| Variable | Default | Validation |
|---|---|---|
| `CHIEF_ECON_LEDGER_ENABLED` | `true` | Boolean |
| `CHIEF_ECON_PUSH_CAP_PER_PR` | `3` | Integer `1..20` |
| `CHIEF_ECON_CI_DURATION_CAP_S` | `1200` | Integer `60..7200` |
| `CHIEF_ECON_REVIEW_ROUNDS_CAP` | `2` | Integer `1..10` |
| `CHIEF_ECON_TOKEN_CAP_S1`..`S4` | `30000` / `60000` / `120000` / `240000` | Integer `1000..2000000` |
| `CHIEF_ECON_MARKER_PREFIX` | `chief-economics-breach` | Lowercase identifier |
| `CHIEF_ECON_WORKFLOW_ID` | `/plt/agent-economics/per-card-budget-ledger/mvp-1/record-card-economics/v01/record-dispatch-ledger` | 7-segment slash path |
