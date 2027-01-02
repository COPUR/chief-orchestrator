# PLT-210 — Red Verification Opens a Draft PR and a Visible Failure Comment

- **Card:** `PLT-210`
- **Family:** `PLT`
- **Traceability:** `UC-PLT-94` / `PLT-FS-45` / `PLT-F139` (`UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-210`)
- **Workflow ID Pattern:** `/plt/verification-failure-visibility/draft-pull-request-failure-report/mvp-1/report-red-verification/v01/publish-failure-status`
- **Gherkin Specs:** `features/backlog/plt_210.feature`, `tests/acceptance/features/plt/145_red_verification_draft_pr.feature`

## 1. Purpose and Guarantees

Failed, timed-out, or missing required verification checks are never silent. `RedVerificationDraftPrWorkflow` evaluates structured verification outcomes deterministically (zero model calls) and enforces pull request draft visibility plus secret-safe failure comments on both the pull request and Kaneo card:

1. **Red + commits ahead + no open PR (`opened_draft`):** Opens a draft pull request and posts one failure comment on the pull request and one on the Kaneo card.
2. **Red + open ready PR (`converted_to_draft`):** Converts the pull request to draft and updates the existing PR and Kaneo failure comments in place using the deterministic marker `<!-- chief-red-verification:<CARD_KEY> -->`.
3. **Red + no branch commit (`no_commit_no_pr`):** Records that no commit was produced and still posts the failure comment on the Kaneo card.
4. **Push-only event (`kept_draft_on_push`):** Pushing a new commit never converts a draft PR back to ready for review.
5. **Green normal verification gate (`converted_to_ready`):** Converts the draft PR back to ready for review only after all required checks pass green through the normal gate, updating existing PR and Kaneo comments to `RESOLVED`.

## 2. Secret Masking and Audit Trail

- Every failure comment includes card key, run ID, commit SHA (or no-commit notice), timestamp, and failing check names.
- Tokens, credentials, database connection URIs, and RFC1918 internal addresses are replaced with `[REDACTED]` before any write.
- Every action appends a secret-masked SHA-256 hash-chained audit entry verifiable via `verify_audit_chain()`.

## 3. Twelve-Factor Configuration (`orchestrator.config.red_verification_draft_pr_env`)

| Variable | Default | Validation |
|---|---|---|
| `CHIEF_RED_VERIFY_ENABLED` | `true` | Boolean; `false` fails closed |
| `CHIEF_RED_VERIFY_BASE_BRANCH` | `main` | Valid git branch name |
| `CHIEF_RED_VERIFY_REQUIRED_CHECKS` | `unit-tests,coverage-gate,golden-principles` | Non-empty comma-separated check names |
| `CHIEF_RED_VERIFY_MARKER_PREFIX` | `chief-red-verification` | Lowercase identifier |
| `CHIEF_RED_VERIFY_WORKFLOW_ID` | `/plt/verification-failure-visibility/draft-pull-request-failure-report/mvp-1/report-red-verification/v01/publish-failure-status` | 7-segment slash path |
