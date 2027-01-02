# PLT-219 — Agents Hold No Long-Lived GitHub Credentials; Trusted Push Step

- **Card:** `PLT-219`
- **Family:** `PLT`
- **Traceability:** `UC-PLT-103` / `PLT-FS-54` / `PLT-F148` (`UC-PLT-BACKLOG` / `PLT-FS-BACKLOG` / `PLT-F-219`)
- **Workflow ID Pattern:** `/plt/credential-isolation/trusted-push-publisher/mvp-1/publish-validated-commits/v01/validate-and-push`
- **Gherkin Specs:** `features/backlog/plt_219.feature`, `tests/acceptance/features/plt/154_credential_free_agents_trusted_push.feature`

## 1. Credential-Free Agent Sandboxes

1. **Credential Stripping (`strip_sandbox_credentials`):** Removes all GitHub tokens (`GH_TOKEN`, `GITHUB_TOKEN`, `GITHUB_PAT`), credential helpers, SSH agent sockets/keys, and `CHIEF_SECRET_*` variables from agent sandbox environments.
2. **Startup Preflight (`assert_sandbox_credential_free`):** Aborts startup before agent execution with `[REDACTED]`-masked violations (`SANDBOX_CREDENTIAL_LEAK_DETECTED`) if any ambient credential or `.git-credentials` store enters the sandbox.

## 2. Trusted Pre-Push Validation and Single-Use Ephemeral Token Publishing

`TrustedPushPublisherWorkflow` delegates remote publishing to a separate trusted CI/CD activity (`validate_and_push_commits`, zero model calls) that enforces four mandatory gates before minting any token:

- **Secret Scan (`SECRET_SCAN_VIOLATION`):** Blocks added diff lines matching token, key, or credential URI signatures.
- **Scope & Fast-Forward Check:** Enforces card branch naming, strict fast-forward ancestry (never force-push), and declared path scope.
- **AST Test-Integrity Scan:** Blocks any deleted, skipped, or weakened existing test or assertion.
- **Gate B Workflow Check (`GATE_B_AUTHORIZATION_REQUIRED`):** Blocks edits under `.github/workflows/`, `policy/`, or `bin/check-*` without explicit Gate B approval.

When all checks pass, a single-use GitHub App installation token (`<= CHIEF_TRUSTED_PUSH_TOKEN_TTL_MAX_S`) is minted, used for one fast-forward publish, and discarded immediately (`finally`), leaving zero token material in Temporal histories, payloads, audit logs, or comments. On failure, zero tokens are minted, zero commits are published, and one `[REDACTED]`-masked summary is upserted on the Kaneo card.

## 3. Twelve-Factor Configuration (`orchestrator.config.trusted_push_publisher_env`)

| Variable | Default | Validation |
|---|---|---|
| `CHIEF_TRUSTED_PUSH_ENABLED` | `true` | Boolean; `false` fails closed |
| `CHIEF_TRUSTED_PUSH_BRANCH_PREFIXES` | `feat/,fix/,chore/,docs/` | Non-empty comma-separated prefixes |
| `CHIEF_TRUSTED_PUSH_PROTECTED_CI_PATHS` | `.github/workflows/,policy/,bin/check-` | Non-empty comma-separated prefixes |
| `CHIEF_TRUSTED_PUSH_TOKEN_TTL_MAX_S` | `300` | Integer `30..3600` |
| `CHIEF_TRUSTED_PUSH_MARKER_PREFIX` | `chief-trusted-push` | Lowercase identifier |
| `CHIEF_TRUSTED_PUSH_WORKFLOW_ID` | `/plt/credential-isolation/trusted-push-publisher/mvp-1/publish-validated-commits/v01/validate-and-push` | 7-segment slash path |
