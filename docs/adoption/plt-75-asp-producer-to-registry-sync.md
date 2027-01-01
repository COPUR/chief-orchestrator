# `[EL-2.6]` Producer-to-Registry Sync on Merge & Release Tag (`PLT-75`)

- **Card**: `PLT-75` (`x2ffimdza6liaqeveubapugv`)
- **Slice**: `EL-2.6` (Dispatch Model, Per-Service PRs, OpenAPI 3.1 Normalization & Scoped GitHub App)
- **Traceability**: `UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-75` · `UC-PLT-46` / `PLT-FS-10` / `PLT-F57`
- **Workflow ID Pattern**: `/plt/asp-catalog-ingestion/api-souq-plus-registry/mvp-1/producer-merge-sync-pr/v01/sync-producer-on-merge`
- **Prerequisites**: `PLT-71` (`EL-2.2` contract & breaking-change CI gate) and `PLT-72` (`EL-2.3` private registry governance & scoped GitHub App)
- **Enforcement Module**: `src/orchestrator/asp_producer_sync.py` (`orchestrator.config.asp_producer_sync_env`)

---

## 1. Zero-PAT Security Model & Owner Push Hold Gate

1. **Owner Push Approval Hold (`NO push until owner approves`)**: While `CHIEF_ASP_REPO_PUSH_APPROVED` (`owner_push_approved`) defaults to `false`, `apply_producer_sync_event` fails closed with `ASP_OWNER_PUSH_APPROVAL_PENDING` on any live push attempt; zero automated pushes occur against the private registry repository before explicit `product-owner` approval, and rollout starts strictly on the two `PLT-76` pilot repos (never bulk-pushed across all repositories).
2. **Scoped GitHub App, Zero Cross-Repo Write PATs & Zero `pull_request_target`**:
   - Producer repositories carry **no cross-repo write PAT secrets** (`ASP_PRODUCER_PAT_SECRET_FORBIDDEN`) and run strictly with `permissions: { contents: read }`.
   - `pull_request_target` is strictly forbidden across both producer and registry workflows (`PULL_REQUEST_TARGET_FORBIDDEN`).
   - All GitHub Actions are pinned by 40-char commit SHA (`actions/checkout`, `actions/create-github-app-token`), and the registry sync workflow authenticates solely as `asp-registry-sync[bot]` scoped to the private registry repository.
   - Because merges performed with `GITHUB_TOKEN` do not trigger downstream `push` workflows, portal and Kong derivation CD pipelines are chained explicitly via `workflow_run` and `workflow_dispatch`.

---

## 2. Seven Mandatory Acceptance Invariants (`EL-2.6`)

1. **Single Clean Per-Service PR Within 5-Minute SLA**: On merge to `main`, the registry sync opens or updates a single deterministic branch (`asp-sync/<owner>/<repo>`) touching strictly `sources/<owner>/<repo>/` within `<= 300` seconds.
2. **Conflict-Free Concurrent Producer Merges**: Concurrent merges from two distinct producer repositories target disjoint shard directories (`sources/<owner>/<repoA>/` vs `sources/<owner>/<repoB>/`) and disjoint PR head branches, eliminating monolithic regeneration conflicts.
3. **Zero Write-Capable Secrets in Producer Repositories**: Enforced by `validate_sync_workflow_security(..., role="producer")` and `apply_producer_sync_event`.
4. **Idempotent Re-Runs (`noop=True`)**: Re-importing the exact same commit SHA and contract specs produces byte-identical shard JSON and contract blobs with zero spurious diffs.
5. **Swagger 2.0 & OpenAPI 3.0 -> OpenAPI `3.1.0` Normalization**: Conventional contract paths (`contracts/`, `openapi/`, `api/`, and build artifacts `build/openapi/`, `target/openapi/`) are detected automatically; OpenAPI `3.0.x` (`nullable: true`) and Swagger `2.0` (`swagger: "2.0"`, `definitions`, `in: body`) are converted deterministically to OpenAPI `3.1.0` before shard storage.
6. **Non-Destructive Version History, `latest` Alias & `oasdiff` Breaking Changelog**: Every accepted `main` push appends the new contract version without deleting prior versions, stores its `oasdiff` / event / MCP breaking-change changelog, and retargets `latestVersion` strictly to the highest stable version published from `main` (pre-releases never move `latest`).
7. **Release Tag Registration & README PoV / ASP Badge Sync**: Registration runs identically on every `refs/tags/v*` release tag; Sections 1–3 of the producer `README.md` (1. PoV & business value, 2. exposed Swagger/OpenAPI table, 3. ASP badge + last-registered version and commit SHA) are rendered and validated for drift without rewriting history or moving `latest` spuriously.
