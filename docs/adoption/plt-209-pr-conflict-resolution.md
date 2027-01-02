# PLT-209 — PR Conflict Detection and Resolution Agent

- **Card:** `PLT-209`
- **Family:** `PLT`
- **Traceability:** `UC-PLT-93` / `PLT-FS-44` / `PLT-F138` (`UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-209`)
- **Workflow ID Pattern:** `/plt/pull-request-conflict-handling/conflict-resolution-agent/mvp-1/resolve-conflicting-pull-request/v01/resolve-conflict`
- **Gherkin Specs:** `features/backlog/plt_209.feature`, `tests/acceptance/features/plt/144_pr_conflict_resolution.feature`

## 1. Architecture and Credential-Free Worktree Isolation

`PrConflictResolutionWorkflow` resolves conflicting open pull requests in isolated temporary git worktrees:

- **Deterministic Run IDs & Pair Cache:** Run IDs derive deterministically from `(card_key, pr_number, expected_pr_head, target_base_sha)` and resolved pairs are cached in `PrConflictStateStore` so unchanged `(PR head SHA, target base SHA)` pairs make zero repeat agent calls. Non-conflicting pull requests also make zero model calls (`noop_no_conflict`).
- **Zero GitHub Credentials in Worktree:** Temporary worktrees run under a sanitized git environment (`sanitized_git_env`) stripped of `GH_TOKEN` and `GITHUB_TOKEN`, and are always removed on completion or abort.

## 2. Four Mandatory Pre-Publish Gates and Trusted Fast-Forward Push

Before publishing (`pushed_fast_forward`), all four checks must pass:

1. **Zero Conflict Markers (`aborted_conflict_markers`):** Scans all tracked files for remaining `<<<<<<<`, `=======`, or `>>>>>>>` lines.
2. **Build Check:** Verifies the merged tree builds cleanly.
3. **Test Suite Check:** Verifies tests pass within `CHIEF_PR_CONFLICT_TEST_TIMEOUT_S`.
4. **AST Test-Integrity Scan (`aborted_test_integrity`):** Parses Python test files before and after resolution to guarantee zero existing tests were deleted, skipped, or weakened.

Immediately before pushing, the trusted push step queries remote head freshness (`git ls-remote`). If the remote PR head moved from `expected_pr_head`, pushing aborts (`aborted_stale_head`) without force-pushing. When fresh, pushing executes a normal fast-forward push (`git push origin HEAD:refs/heads/<branch>`, never `--force`). On any abort, one `[REDACTED]`-masked diagnostic report is upserted in place on both the pull request and Kaneo card.

## 3. Twelve-Factor Configuration (`orchestrator.config.pr_conflict_resolution_env`)

| Variable | Default | Validation |
|---|---|---|
| `CHIEF_PR_CONFLICT_ENABLED` | `true` | Boolean; `false` fails closed |
| `CHIEF_PR_CONFLICT_BASE_BRANCH` | `main` | Valid git branch name |
| `CHIEF_PR_CONFLICT_TEST_TIMEOUT_S` | `120` | Integer `1..1800` |
| `CHIEF_PR_CONFLICT_MARKER_PREFIX` | `chief-pr-conflict` | Lowercase identifier |
| `CHIEF_PR_CONFLICT_WORKFLOW_ID` | `/plt/pull-request-conflict-handling/conflict-resolution-agent/mvp-1/resolve-conflicting-pull-request/v01/resolve-conflict` | 7-segment slash path |
