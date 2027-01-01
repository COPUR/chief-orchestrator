# `[EL-2.3]` Private Registry Repository Governance, Ruleset, `CODEOWNERS` & Scoped GitHub App (`PLT-72`)

- **Card**: `PLT-72` (`u7wfueluatmfk38qu7fubo01`)
- **Slice**: `EL-2.3` (Private Registry Repository Governance & Bot-PR Policy)
- **Traceability**: `UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-72` · `UC-PLT-44` / `PLT-FS-10` / `PLT-F54`
- **Workflow ID Pattern**: `/plt/asp-registry-platform/api-souq-plus-registry/mvp-1/registry-repo-ruleset-app/v01/configure-asp-repo`
- **Prerequisites**: `PLT-70` (`EL-2.1` Draft 2020-12 manifest schema) and `PLT-80` (`EL-2.3a` brand/domain/package collision check) + explicit `product-owner` push approval
- **Enforcement Module**: `src/orchestrator/asp_registry_repo_gov.py` (`orchestrator.config.asp_registry_repo_gov_env`)

---

## 1. Owner Push Gate & `PLT-80` (`EL-2.3a`) Collision Check Sign-Off

1. **Zero Unapproved Push**: While `CHIEF_ASP_REPO_PUSH_APPROVED` defaults to `false`, `evaluate_registry_push_readiness` fails closed with `ASP_OWNER_PUSH_APPROVAL_PENDING` — zero automated writes or ruleset mutations are pushed to the private registry repository before explicit `product-owner` approval.
2. **Attached `PLT-80` (`EL-2.3a`) Brand Collision Verdict (`2026-12-04`)**:
   - Verdict: **`PROCEED WITH MITIGATIONS`** for private repository / internal registry use (`PLT-72` unblocked); **do NOT** expose `souq` variants or unscoped `ASP` as a public developer portal brand, public DNS domain, or public package name.
   - Pre-first-push history must scan clean with `gitleaks` (`0` findings) and enforce `ci-auditor.yml` (`strict-pinning: true`, `forbid-python: true`).

---

## 2. `main` Ruleset & `CODEOWNERS` Contract

- **`main` Branch Ruleset**:
  - Pull Request required (`pull_request_required: true`), force-push forbidden (`non_fast_forward_forbidden: true`), branch deletion forbidden (`deletion_forbidden: true`).
  - Five required status checks:
    1. `audit / gitleaks`
    2. `audit / repository audit`
    3. `review / verdict`
    4. `ci-approver`
    5. `registry / validate-and-build`
- **`CODEOWNERS` Protected Globs**:
  - `/kong/**` (and `/gateway/**`) -> platform + security human review (never auto-merged)
  - `/.github/**` -> platform + security human review
  - `/schemas/**` (and `/schema/**`) -> platform + security human review

---

## 3. Scoped GitHub App & Bot-PR Separation of Duties

- **Dedicated Scoped GitHub App (`asp-registry-sync`)**:
  - Write permissions (`contents: write`, `pull_requests: write`, `metadata: read`) installed **ONLY** on the private registry repository (`ASP_GITHUB_APP_WRITE_SCOPE_EXCEEDED` rejects any second write repo).
  - Zero cross-repo write PAT secrets in any producer repository (`ASP_PRODUCER_PAT_SECRETS_FORBIDDEN`).
- **Bot-PR Identity & `ci-approver` Auto-Merge vs Human-Hold Rules**:
  - Separation of duties: PR opener `asp-registry-sync[bot]` and merger `cicd-agent[bot]` MUST be distinct identities (`ASP_OPENER_AND_MERGER_MUST_DIFFER`).
  - **Auto-Approve (`verdict = "approve"`)**: Catalog-only per-service shard PRs touching strictly `sources/<owner>/<repo>/**` and `catalog/**` with green checks, non-public exposure delta, and zero breaking transitions do NOT get stuck on `hold`.
  - **Mandatory Human Hold (`verdict = "hold"`)**: Any PR touching `kong/**`, `gateway/**`, `schemas/**`, `.github/**`, `CODEOWNERS`, `.gitleaks.toml`, `exposure: public` transitions, or breaking contract transitions is held for human review.
