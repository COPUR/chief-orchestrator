# Chief Orchestrator Installation and Setup Guide

- **Card**: `PLT-223` (part of epic `PLT-204`)
- **Traceability**: `UC-PLT-107` -> `PLT-FS-58` -> `PLT-F152` -> `tests/acceptance/features/plt/158_installation_setup_walkthrough.feature`
- **Workflow ID Pattern**: `/plt/operator-onboarding/installation-setup-docs/mvp-1/verify-clean-room-install/v01/run-doc-walkthrough`
- **Clean-Room Verification**: Every fenced `walkthrough:<phase>` block in this guide is extracted and executed automatically in CI against local doubles with zero external network calls and zero model calls.

---

## Prerequisites

Prepare an isolated operator workstation or container host with the following runtime capabilities before bootstrapping:

- **Python**: Python `3.12+` with `venv` and `pip` available on `PATH`.
- **Git**: Git `2.40+` with worktree support enabled.
- **Container & Sandbox Runtime**: Rootless container runtime capable of enforcing non-root execution, read-only root filesystems, and egress allowlists.
- **CLI Tools**: `gh` CLI (authenticated via short-lived GitHub App installation tokens) and `gitleaks` for pre-publish secret scanning.
- **Resource Guard**: Local host resource guard enabled so heavy test suites stay inside configured CPU, memory, and swap bounds.

---

## Services

Start core services in the dependency order below so each layer finds its upstream ready:

1. **Temporal Server** — Runs the family's configured namespace (`CHIEF_TEMPORAL_NAMESPACE`) and manages deterministic workflow histories and task queues.
2. **State & Audit Stores** — Stores hash-chained audit logs, idempotent deduplication cursors, and economics ledgers atomically.
3. **Kaneo Bridge** — Synchronizes card intake, comments, and review handoffs using per-squad MCP identities.
4. **Sandbox Runner** — Executes isolated agent worktrees with zero repository credentials and symbolic egress filtering.
5. **Trusted Publisher** — Verifies remote head freshness, runs secret and test-integrity gates, and performs non-force fast-forward publishes.
6. **Family Worker Queues** — Polls `chief-<family>` queues (such as `chief-plt`) within configured WIP caps.

---

## Configuration

All runtime settings are loaded exclusively through `src/orchestrator/config.py` (Twelve-Factor Factor III). Never hard-code endpoints, credentials, or model names in source files.

| Key | Default | Purpose |
|---|---|---|
| `CHIEF_TEMPORAL_NAMESPACE` | `default` | Temporal namespace for the owning family registry |
| `CHIEF_MODEL_ROLE_IMPLEMENTER` | `role:implementer` | Provider-agnostic role alias for implementation tasks |
| `CHIEF_MODEL_ROLE_REVIEWER` | `role:reviewer` | Provider-agnostic role alias for independent review tasks |
| `CHIEF_MAX_WIP_PER_FAMILY` | `2` | Maximum concurrent active cards per family queue |
| `CHIEF_MAX_REVIEW_ROUNDS` | `2` | Escalation ceiling before requesting architect review |
| `CHIEF_EGRESS_ALLOWLIST_TEMPLATE` | `symbolic:git-forge,pkg-mirror` | Symbolic egress template enforced by the sandbox runner |
| `CHIEF_DOCS_WALKTHROUGH_ENABLED` | `true` | Enables clean-room documentation verification in CI |
| `CHIEF_DOCS_CMD_TIMEOUT_S` | `30` | Per-command timeout in seconds during clean-room runs |
| `CHIEF_DOCS_MAX_TOTAL_S` | `90` | Total wall-clock budget in seconds for walkthrough verification |
| `GATE_B_MERGE_PAUSED` | `true` | Config-only pause control for Gate B autonomous landing |

---

## Secrets by name only

Secrets are injected strictly at runtime through environment variables or a secret manager. Zero secret values appear in this repository or its logs.

| Secret Name | Purpose | Role Scope | Rotation Cadence |
|---|---|---|---|
| `CHIEF_KANEO_API_KEY` | Authenticates Kaneo card comments and intake reads | `chief-worker`, `kaneo-bridge` | Every 30 days |
| `CHIEF_GITHUB_APP_KEY` | Mints short-lived GitHub App installation tokens for the trusted publisher | `trusted-publisher` only (absent in sandboxes) | Every 90 days |
| `CHIEF_AUDIT_HMAC_KEY` | Signs hash-chained audit records and tamper checks | `audit-writer`, `independent-auditor` | Every 90 days |

---

## First run

Bootstrap a fresh orchestrator instance from zero. This registers workflows, validates configuration keys and named secrets, records owner model-boundary confirmation, and runs a dry-run dispatch without touching external services:

```bash walkthrough:bootstrap
python3 -m orchestrator.installation_docs_walkthrough bootstrap --state-dir $STATE_DIR --dry-run
```

---

## Health checks

Verify that workers, queue polling, the sandbox runner double, and the audit store all report ready:

```bash walkthrough:health
python3 -m orchestrator.installation_docs_walkthrough health --state-dir $STATE_DIR
```

---

## Upgrade

Before rolling a new worker image, run workflow versioning and deterministic replay verification against the bootstrapped state to confirm zero non-deterministic history breaks:

```bash walkthrough:upgrade
python3 -m orchestrator.installation_docs_walkthrough upgrade --state-dir $STATE_DIR --replay-check
```

---

## Rollback

If a post-upgrade verification or canary check fails, run a rollback dry-run against the recorded known-good marker to validate workflow reset safety, saga compensations, and revert pull request preparation:

```bash walkthrough:rollback
python3 -m orchestrator.installation_docs_walkthrough rollback --state-dir $STATE_DIR --dry-run
```

---

## Troubleshooting

| Symptom | Likely Cause | Operator Fix |
|---|---|---|
| Startup fails with `ConfigError` | Invalid or out-of-bounds environment key | Check `Configuration` table bounds and fix the offending env var |
| Permission denied on publish | Sandbox attempted publish without trusted publisher | Route publish through `trusted-publisher` with `CHIEF_GITHUB_APP_KEY` |
| Egress blocked in sandbox | Destination absent from `CHIEF_EGRESS_ALLOWLIST_TEMPLATE` | Add approved symbolic mirror template or use local double |
| Conflict abort on open PR | Branch conflicts or AST test-integrity check failed | Inspect masked PR report, resolve conflict cleanly, keep all tests intact |
| Budget alert triggered | Push count, CI duration, or band token cap exceeded | Review economics ledger on card and reduce batch size before retry |
