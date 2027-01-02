# PLT-217 — Function-Level Targeted Fix Workflow

- **Card:** `PLT-217`
- **Family:** `PLT`
- **Traceability:** `UC-PLT-101` / `PLT-FS-52` / `PLT-F146` (`UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-217`)
- **Workflow ID Pattern:** `/plt/targeted-fix/function-scoped-fix/mvp-1/fix-single-symbol/v01/verify-symbol-scope`
- **Gherkin Specs:** `features/backlog/plt_217.feature`, `tests/acceptance/features/plt/152_function_targeted_fix_workflow.feature`

## 1. Red-First Staging and Deterministic Python AST Scope Guard

1. **Red-First Test Proof (`MISSING_RED_FIRST_PROOF`):** Requires pre-fix failing test proof (`RedTestProof`) committed and proven red against the unmodified base symbol before any production edit runs, while forbidding edits or deletions on existing test functions (`EXISTING_TEST_MODIFIED_FORBIDDEN`).
2. **Zero-Model-Call AST Scope Verification (`verify_python_ast_symbol_scope`):** Compares base and head Python ASTs of production files and permits modifications strictly inside `target_symbol` and declared `allowed_helpers` (capped by `CHIEF_TARGETED_FIX_MAX_HELPERS`). Modifications to any other module, import, global assignment, class header/decorator, or unlisted sibling function are flagged immediately.
3. **Out-of-Scope Halt (`halted_out_of_scope`):** When a defect requires editing outside the target symbol and allowlisted helpers, `FunctionTargetedFixWorkflow` stops before pushing any out-of-scope pull request and upserts one comment on the Kaneo card asking for a normal card.

## 2. Full Regression and Draft-PR Failure Visibility

- **Green Verification (`opened_verified_pr`):** Opens one verified ready pull request idempotently once red-first proof, AST scope, and full regression pass green.
- **Red Verification (`red_verification_draft_pr`):** Opens or converts the pull request to draft and upserts one `[REDACTED]`-masked failure comment on both the pull request and Kaneo card, backed by a SHA-256 hash-chained audit trail.

## 3. Twelve-Factor Configuration (`orchestrator.config.function_targeted_fix_env`)

| Variable | Default | Validation |
|---|---|---|
| `CHIEF_TARGETED_FIX_ENABLED` | `true` | Boolean; `false` fails closed |
| `CHIEF_TARGETED_FIX_MAX_HELPERS` | `3` | Integer `0..10` |
| `CHIEF_TARGETED_FIX_MAX_MODEL_CALLS` | `2` | Integer `1..5` |
| `CHIEF_TARGETED_FIX_MAX_TOKENS` | `40000` | Integer `1000..200000` |
| `CHIEF_TARGETED_FIX_MARKER_PREFIX` | `chief-targeted-fix` | Lowercase identifier |
| `CHIEF_TARGETED_FIX_WORKFLOW_ID` | `/plt/targeted-fix/function-scoped-fix/mvp-1/fix-single-symbol/v01/verify-symbol-scope` | 7-segment slash path |
