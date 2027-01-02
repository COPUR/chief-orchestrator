# Legacy Unreviewed `main` Commits Inventory & `DEC-41` Remediation Gate (`PLT-60`)

- **Card**: `PLT-60` (`wit8e54u8zm36izdq2gqondr`)
- **Title**: `[FIX-MAIN-PLT] PR'sız main commitleri: 4 repo — DEC kararına göre retro-review/geri dönüş`
- **Traceability**: `UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-60` · `UC-PLT-42` / `PLT-FS-07` / `PLT-F90`
- **Workflow ID Pattern**: `/plt/legacy-commit-inventory/repo-ci-guardrails/mvp-1/plt-retro-review-commits/v01/retro-review-main-commits`
- **Linked Human Decision Gate**: `DEC-41` (`[DEC-PROP] PR'sız main commitleri (20 EV repo, 2026-12-02)`) — currently `Proposed` (`product-owner` decision required)
- **Enforcement Module**: `src/orchestrator/plt_main_commit_audit.py` (configured via `orchestrator.config.plt_main_commit_audit_env`)

---

## 1. Verified Read-Only Inventory Across 4 PLT Repositories (`2026-12-02`)

On `2026-12-02`, four commits entered `main` across the PLT Platform squad repositories without an associated Pull Request or `cicd-agent` merge, constituting an `[OPS-RULES]` **Rule 5** (`No direct push to main`) process deviation:

| Repository | Direct `main` Commit (40-char SHA) | Timestamp (UTC) | Initial CI Check State | Commit Summary & Subsequent Audit Context |
| :--- | :--- | :--- | :--- | :--- |
| `COPUR/EV_PNC_docs` | `1529ef3e63291430e318f3dfbf56e9f3656f98d8` | `2026-12-02T03:37:37Z` | `green` | `chore(arch): enforce ADR-0021/0022/0023 guardrails and port docs/packaging validators to Go 1.27`. Separate open `PR #14` (`077a30b`) was `CHANGES_REQUESTED`, closed on `2026-12-24`, and reconciled under `PLT-57` (`PR #104`). |
| `COPUR/EV_PNC_infra` | `8d2b54ec4278f1082a0a7d38c7a8ea77d5674043` | `2026-12-02T03:39:55Z` | `green` | `chore(arch): port platform infra validator to Go 1.27 (ADR-0021 zero-Python)`. Subsequent changes entered via reviewed PRs (`#4`, `#18`–`#27`). |
| `COPUR/EV_PNC_infra-modules` | `f00e29f8dac1ac64220e071509e8bd3d220c6e66` | `2026-12-02T03:25:47Z` | `green` | `refactor(infra-modules): port governance CLIs to Go 1.27 and enforce zero-Python gate (ADR-0021)`. Follow-up `PR #12` aligned `review.yml` SHA pinning and Dependabot updates. |
| `COPUR/EV_PNC_simulator` | `9c46fb9c0408cb901800b66577b52eab841dc7cb` | `2026-12-02T04:08:25Z` | `test_job_failure` | `feat(sim): migrate EV_PNC_simulator to Go 1.27 (ADR-0021 Zero-Python)`. Audit/gitleaks passed while the legacy `test` check-run recorded `failure` on `9c46fb9`; subsequent simulator cards (`PLT-42`, `PLT-43`, `PLT-45`, `PLT-52`) run full `go test -race ./...` via PRs (`#22`–`#25`). |

---

## 2. `DEC-41` Governance Gate & Post-Decision Execution Protocol

Per `[OPS-RULES]` Rule 5 and Rule 6, squad agents MUST NOT invent an owner decision or mutate `main` history without `product-owner` approval on **`DEC-41`**:

1. **Fail-Closed Hold While `DEC-41` Is `Proposed`**: `evaluate_remediation` rejects any revert or exception closure with `DEC_DECISION_PENDING_HOLD` until `CHIEF_FIX_MAIN_PLT_DEC_STATUS=Accepted`.
2. **Option A (`retro_review_pr`)**: Keep the 4 historical commits in `main` history (preserving SHA pins referenced across downstream workflows such as `f00e29f8dac1ac64220e071509e8bd3d220c6e66`), perform line-by-line retro-review per repository, close any findings via card-tagged fix PRs (`feat/plt-60-*`) with 40-char head SHAs and green CI, and record the `DEC-41` exception.
3. **Option B (`revert_and_pr`)**: Only if explicitly chosen by `product-owner` on `DEC-41`, open card-tagged revert+reapply PRs (`fix/plt-60-*`) reviewed and merged solely by `cicd-agent` / `product-owner` (never via direct `main` push).

---

## 3. Twelve-Factor Configuration (`orchestrator.config.plt_main_commit_audit_env`)

- `CHIEF_FIX_MAIN_PLT_ENABLED` (boolean, default `true`; `false` fails closed)
- `CHIEF_FIX_MAIN_PLT_CARD_ID` (card key, default `PLT-60`)
- `CHIEF_FIX_MAIN_PLT_DEC_CARD` (`DEC-<n>`, default `DEC-41`)
- `CHIEF_FIX_MAIN_PLT_DEC_STATUS` (`Proposed` | `Accepted` | `Rejected`, default `Proposed`)
- `CHIEF_FIX_MAIN_PLT_DEC_OPTION` (`none` | `retro_review_pr` | `revert_and_pr`, default `none`)
- `CHIEF_FIX_MAIN_PLT_WORKFLOW_ID` (7-segment workflow ID, default `/plt/legacy-commit-inventory/repo-ci-guardrails/mvp-1/plt-retro-review-commits/v01/retro-review-main-commits`)
