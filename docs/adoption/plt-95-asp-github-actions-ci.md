# PLT-95 — `[TEST-P1-22]` `Api-Souq-Plus` GitHub Actions CI & Registry Contract Gate

- **Card:** `PLT-95`
- **Programme:** `[TEST-P1-22]` (pairs with `PLT-69`, `PLT-71`, `PLT-72`, `PLT-75`)
- **Family:** `PLT`
- **Owner (Role):** `cicd-devsecops`
- **Traceability:** `UC-PLT-45` / `PLT-FS-10` / `PLT-F67` (`UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-95`)
- **Workflow ID Pattern:** `/plt/asp-contract-ci-gate/api-souq-plus-registry/mvp-1/asp-github-actions-ci/v01/enforce-asp-pr-ci`
- **Gherkin Specs:** `features/backlog/plt_95.feature`, `tests/acceptance/features/plt/67_asp_github_actions_ci.feature`

## 1. Required Pull-Request CI Workflow (`registry / validate-and-build`)

1. **Free Self-Hosted & SHA-Pinned CI (`render_asp_registry_ci_workflow`):** Renders `.github/workflows/registry-ci.yml` (`name: registry`, job `validate-and-build`) aligned directly with the `PLT-72` `main` ruleset required status check `registry / validate-and-build`.
2. **Least-Privilege Workflow Security:** Enforces `permissions: { contents: read }`, `concurrency` cancellation, `["self-hosted", "copur-free", "linux", "arm64"]` runners, 40-char SHA Action pins, zero `pull_request_target` (`PULL_REQUEST_TARGET_FORBIDDEN`), and zero bypass flags.
3. **Owner Hold Gate (`ASP_OWNER_PUSH_APPROVAL_PENDING`):** Consistent with `PLT-72` and `PLT-75`, live pushes to the private `Api-Souq-Plus` repository hold fail-closed until `CHIEF_ASP_REPO_PUSH_APPROVED=true` is granted by the `product-owner`.

## 2. Unit-Test Coverage and Registry Contract Gate (`AspGitHubActionsCiWorkflow`)

- **Tests & `>= 85%` Coverage:** Rejects pull requests when unit tests fail or measured coverage drops below `85.0%`.
- **Manifest & Breaking-Change Gate (`evaluate_registry_contract_bundle`):** Validates Draft 2020-12 manifest fields (`schemaVersion`, `serviceId`, `ownerRole`, `exposure`, `version`, `contracts`), holds `exposure: public` transitions per `PLT-80`, enforces OpenAPI `3.1.x`, and blocks removed operations (`BREAKING_OPENAPI_OPERATION_REMOVED`) unless paired with a major version bump and `migrationNote`.

## 3. Twelve-Factor Configuration (`orchestrator.config.asp_github_actions_ci_env`)

| Variable | Default | Validation |
|---|---|---|
| `CHIEF_ASP_CI_ENABLED` | `true` | Boolean; `false` fails closed |
| `CHIEF_ASP_REPO_PUSH_APPROVED` | `false` | Boolean owner hold gate |
| `CHIEF_ASP_CI_REQUIRED_CHECK_NAME` | `registry / validate-and-build` | Non-empty ruleset status check |
| `CHIEF_ASP_CI_MIN_COVERAGE_PCT` | `85.0` | Float `85.0..100.0` |
| `CHIEF_ASP_CI_WORKFLOW_ID` | `/plt/asp-contract-ci-gate/api-souq-plus-registry/mvp-1/asp-github-actions-ci/v01/enforce-asp-pr-ci` | 7-segment slash path |
