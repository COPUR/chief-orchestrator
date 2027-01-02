# PLT-211 — Review Comment Triage Against the Code

- **Card:** `PLT-211`
- **Family:** `PLT`
- **Traceability:** `UC-PLT-95` / `PLT-FS-46` / `PLT-F140` (`UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-211`)
- **Workflow ID Pattern:** `/plt/pull-request-review-handling/review-comment-triage/mvp-1/triage-review-comments/v01/evaluate-and-apply-review`
- **Gherkin Specs:** `features/backlog/plt_211.feature`, `tests/acceptance/features/plt/146_review_comment_triage.feature`

## 1. Trust Filter and Idempotent Evaluation

1. **Author Trust First:** Only review comments from `OWNER`, `MEMBER`, `COLLABORATOR`, or configured internal reviewer identities (`CHIEF_REVIEW_TRIAGE_TRUSTED_REVIEWERS`) are accepted for evaluation. Comments from untrusted authors are dropped immediately with zero model batches and zero code edits (`untrusted_ignored`).
2. **Head-Scoped Idempotency & Batch Cap:** Trusted comments are treated strictly as structured data, deduplicated by `(comment_id, body_hash, head_sha)`, and bounded per head by `max_batches_per_head` and `max_comments_per_batch`.

## 2. Code-Verified Classification, Test-First Fixes, and `Not doing` Log

- **`valid` findings:** Applied strictly test-first — committing a failing `red_test` reproducing the defect before the minimal `green_fix` and running full verification.
- **`not-doing` findings:** Items already resolved on the current head, out of scope, or conflicting with repository gates are recorded with their comment ID and secret-masked technical reason inside an updatable `## Not doing` section of the pull request description.

## 3. Separation of Duties (`SOD_SELF_APPROVAL_FORBIDDEN`)

`ReviewCommentTriageWorkflow` records every drafter identity that commits fixes on a pull request. Any attempt by that drafter identity to approve the pull request is rejected fail-closed with `SOD_SELF_APPROVAL_FORBIDDEN`; approval requires an independent reviewer identity or the owner.

## 4. Twelve-Factor Configuration (`orchestrator.config.review_comment_triage_env`)

| Variable | Default | Validation |
|---|---|---|
| `CHIEF_REVIEW_TRIAGE_ENABLED` | `true` | Boolean; `false` fails closed |
| `CHIEF_REVIEW_TRIAGE_ALLOWED_ASSOCIATIONS` | `OWNER,MEMBER,COLLABORATOR` | Non-empty subset of `{OWNER, MEMBER, COLLABORATOR}` |
| `CHIEF_REVIEW_TRIAGE_TRUSTED_REVIEWERS` | `independent-reviewer,engineering-lead,owner` | Non-empty comma-separated identities |
| `CHIEF_REVIEW_TRIAGE_MAX_BATCHES` | `2` | Integer `1..5` |
| `CHIEF_REVIEW_TRIAGE_MAX_BATCH_SIZE` | `5` | Integer `1..10` |
| `CHIEF_REVIEW_TRIAGE_WORKFLOW_ID` | `/plt/pull-request-review-handling/review-comment-triage/mvp-1/triage-review-comments/v01/evaluate-and-apply-review` | 7-segment slash path |
