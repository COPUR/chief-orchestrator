# PLT-214 — Workflow Reset to a Chosen Point and Saga Compensation

- **Card:** `PLT-214`
- **Family:** `PLT`
- **Traceability:** `UC-PLT-98` / `PLT-FS-49` / `PLT-F143` (`UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-214`)
- **Workflow ID Pattern:** `/plt/workflow-recovery/reset-saga-compensation/mvp-1/reset-workflow-run/v01/execute-reset-compensation`
- **Gherkin Specs:** `features/backlog/plt_214.feature`, `tests/acceptance/features/plt/149_workflow_reset_saga_compensation.feature`

## 1. Reset Inspection, Dry-Run Preview, and Durable Saga Ledger

1. **Reset Point Query (`list_reset_points`):** Lists valid completed workflow-task boundaries and all external side effects recorded after each event in reverse compensation order.
2. **Zero-Mutation Preview (`dry_run`):** Previews target event and reverse compensations (`comment`, `card_status`, `pull_request`, `branch`) without mutating Temporal runs, Git branches, pull requests, Kaneo cards, or dispatch records.
3. **Durable Saga Ledger (`SagaLedgerStore`):** Registers forward side effects (`workflow.patched` guarded and replay-verified) and keys each compensation execution by `(run_id, reset_request_id, step_id)` so retried resets skip already-compensated steps idempotently.

## 2. Reverse Compensation, History Preservation, and Fail-Closed Guards

- **Reverse Order Before Temporal Reset:** `WorkflowResetSagaWorkflow` runs post-event compensations in strict reverse chronological order before calling Temporal reset.
- **Non-Destructive History Preservation:** Original Temporal run histories, Git commits, comments, and audit records are never deleted — branches are archived under `archive/superseded/...`, superseded pull requests transition to `closed_superseded`, card status restores cleanly, and dispatch records rewind without fake failed entries.
- **Fail-Closed & Audit Trail:** Unauthorized operator roles (`UNAUTHORIZED_OPERATOR_ROLE`), invalid workflow-task events (`INVALID_RESET_EVENT`), or compensation errors abort before Temporal reset and append `[REDACTED]`-masked SHA-256 hash-chained audit records.

## 3. Twelve-Factor Configuration (`orchestrator.config.workflow_reset_saga_env`)

| Variable | Default | Validation |
|---|---|---|
| `CHIEF_WF_RESET_ENABLED` | `true` | Boolean; `false` fails closed |
| `CHIEF_WF_RESET_DEFAULT_NAMESPACE` | `fam-plt` | Lowercase namespace identifier |
| `CHIEF_WF_RESET_ALLOWED_ROLES` | `owner,engineering-lead,platform-operator` | Non-empty comma-separated roles |
| `CHIEF_WF_RESET_ARCHIVE_BRANCH_PREFIX` | `archive/superseded` | Safe git ref prefix |
| `CHIEF_WF_RESET_WORKFLOW_ID` | `/plt/workflow-recovery/reset-saga-compensation/mvp-1/reset-workflow-run/v01/execute-reset-compensation` | 7-segment slash path |
