# chief-orchestrator

Temporal-based orchestrator for the owner's engineering chiefs. It drives a chief's Kaneo card through spec, dispatch, PR, CI and
architect watch, runs the TDD, security and policy gates, reaches a merge decision, and manages release packages.

> **Phase 0 is a dry run.** On `main` the orchestrator reads Kaneo and GitHub and records what it *would* do under `var/`. It
> never merges, never sends to a chief, never writes to Kaneo and never pushes. Read
> [docs/architecture](docs/architecture/README.md) for what is live, what is outside this repo and what exists only on a branch.

## Architecture

Start at [docs/architecture/README.md](docs/architecture/README.md): system context, containers and components, sequence
diagrams (card to merge, CVE rescan, release, Artifact Steward, acceptance isolation), activity flow, deployment, security and
the decision index. Diagrams are Mermaid and render on GitHub. A docs check keeps them honest (below).

## Quick start

```bash
bin/up.sh --setup          # Temporal (127.0.0.1:7233, namespace agentops) + UI (http://127.0.0.1:8233); needs the keychain secret
bin/worker.sh start        # worker on queue chief-den (nohup; logs are masked)
PYTHONPATH=src .venv/bin/python -m orchestrator.cli list 'Chief="DEN"'
bin/measure.sh             # full measurement: all suites, real coverage, writes var/kpi.json
```

The acceptance tests use their own Temporal (`compose.acceptance.yml`, 127.0.0.1:7243, started by `bin/acc-temporal.sh`).
They never touch the live one.

## Multi-source intake and reports

Work comes in from **Kaneo, Jira Cloud, Figma, the web chat panel and an MCP server** and becomes one canonical `WorkItem`
(Gherkin acceptance and KPIs are mandatory; without them the item is `needs_refinement` and never dispatched). The
`IntakeWorkflow` runs on its own Temporal queue `intake`: normalize, dedupe, Gherkin lint (official parser), KPI check,
link or (recorded) create the Kaneo card, hand to the chief (recorded in Phase 0), mirror the status back to the source.
Reports (`engineering_daily`, `po_weekly`, `stakeholder_weekly`) are built only from records and go out through sinks
(md/html file, JSON, email draft never sent, Kaneo/Jira/Figma comments recorded while dry run). Every input and output is a
versioned port adapter; adding one needs no core change: [docs/architecture/adapters.md](docs/architecture/adapters.md).

```bash
PYTHONPATH=src .venv/bin/python -m orchestrator.intake.service adapters            # registered + enabled adapters
PYTHONPATH=src .venv/bin/python -m orchestrator.intake.service worker              # intake worker on queue intake
PYTHONPATH=src .venv/bin/python -m orchestrator.intake.service http                # webhooks + MCP on 127.0.0.1:8770
PYTHONPATH=src .venv/bin/python -m orchestrator.intake.service mcp-stdio           # MCP over stdio (token in CHIEF_INTAKE_MCP_TOKEN)
PYTHONPATH=src .venv/bin/python -m orchestrator.intake.service poll jira           # one poll round through IntakePollWorkflow
PYTHONPATH=src .venv/bin/python -m orchestrator.intake.service report po_weekly    # report to the enabled report sinks
PYTHONPATH=src .venv/bin/python -m orchestrator.intake.tokens <agent> intake.submit,intake.read   # mint an MCP token (hash only stored)
docker compose -f deploy/intake/compose.yaml --profile intake up -d                # container services (opt-in)
```

Jira, Figma and Kaneo sources and all external sinks are **disabled by default**; `intake.dry_run` stays `true`. Secret names
are in `config/intake.env.example` (template only, no values).

## Configuration: one loader

All configuration is loaded, defaulted and validated in `src/orchestrator/config.py` from `config/orchestrator.yaml` and
`CHIEF_*` environment overrides. No other module reads configuration, and `tests/unit/test_repo_hygiene.py` fails if one does.
The file holds service names, never secret values.

## AuthN and RBAC

The web GUI (`web.py`, `auth.py`) requires a login (PBKDF2-SHA256 hashes in the keychain; OIDC with PKCE is wired for the ELMS
Keycloak realm). Roles: `viewer` reads; `release-manager` also plans. Mutations need a CSRF header and the right role.
Details and the identity table: [docs/architecture/06-security.md](docs/architecture/06-security.md).

## Secrets

Tokens live in the macOS keychain (or `/run/secrets` in containers), never in git, files or logs (`mask.py`). `.gitignore`
covers `.env*`, `*.env`, `tokens.env`, keys, `bin/setup-*-pat.sh`, `var/`, `.venv`, build output and caches. Gitleaks runs over
the whole history in CI and before every push.

## Testing and TDD gates

Non-negotiable rules (the owner):

* Tests first. Unit, functional, integration and acceptance suites; **no test is ever deleted, skipped or weakened.**
* Real coverage: branch coverage of `src/orchestrator` at or above **85 %** with no omit and no pragma.
* Cumulative regression: `regression/chief-orch.manifest` lists every inherited test id; each must still pass on the current head.
  Add ids, never remove.
* Locked acceptance files are protected by `acceptance.sha256`; changing one needs the owner's approval.
* `bin/measure.sh` runs the whole suite on isolated queues and writes `var/kpi.json`; the gate requires `status: met`,
  0 failed, 0 skipped, `inherited_missing: 0` and the SHA check.

```bash
PYTHONPATH=src .venv/bin/python -m pytest tests -q -p no:cacheprovider      # everything (needs the Mac host)
PYTHONPATH=src .venv/bin/python -m pytest tests/unit/test_docs_architecture.py tests/unit/test_repo_hygiene.py   # host-independent gates
```

**Docs check.** `tests/unit/test_docs_architecture.py` fails if a diagram names a module, queue, workflow, activity or
external component that is not in `docs/architecture/inventory.yaml`, if an inventory entry is not backed by code or config
(on `main`, or on the branch recorded in `branch-files.lock`), or if any Mermaid block does not parse with the real Mermaid
parser (`tools/mermaid-check`). After a branch changes, refresh the lock with `python tools/docs_snapshot.py write`.

**CI** (`.github/workflows/ci.yml`) is free-only: free standard GitHub-hosted Linux runners when public, self-hosted runners (label `copur-free`) when private, no paid
service. It runs the docs and hygiene tests and the shift-left security gate (`bin/ci-security.sh`: gitleaks over the whole
history, osv-scanner on lockfiles, trivy for critical findings). The full measurement needs the Mac host and is run locally on
the exact commit before each push.

## Branch status

Feature branches are local on the owner's Mac unless the last column says otherwise. "Reported" numbers are the builders' own
reports from 9 Dec 2026, not re-measured for this document.

| Branch | What it adds | Reported state | On `main` | Pushed |
|---|---|---|---|---|
| `main` | Phase 0 orchestrator, release management, web GUI, isolated acceptance Temporal | 381 tests, branch coverage 97.66 %, KPI met (at `1d038a9`) | n/a | yes |
| `feature/kaneo-assign-only` | Assign-only Kaneo client for the orchestrator | based on the acceptance-Temporal commits | no | no |
| `feature/launchd-workers` | LaunchAgents for the workers, worker boot, masked capped logs | live: the two running workers come from a merge of this and `feature/shift-left-cve` | no | no |
| `feature/shift-left-cve` | Nightly CVE rescan on queue `security-cve`, shift-left pre-push gate | schedule `cve-rescan` live and unpaused | no | no |
| `feature/platform-services` | Platform adapters, one service entrypoint, OCI image, compose, kustomize | 578 tests, 98 % coverage, journey green; **not switched over** | no | no |
| `feature/disk-janitor` | Artifact Steward 0.1.0: event-driven artifact deletion on queue `janitor` | 773 tests, 96 % coverage; first real pass freed 1.76 GiB; nightly schedule paused | no | no |
| `feature/agent-aaa` | Agent identities, RBAC, IAM audit (audit mode) | design status Proposed | no | no |
| `runtime/chief-orch` | Merge of launchd and shift-left branches that the live workers run from | internal | no | no |

Branches are pushed only after their own gates pass (full measurement, gitleaks, osv-scanner, trivy), each through its own PR.

## Layout

```
src/orchestrator/   workflows, activities, gates, release management, web GUI, config loader
config/             the single configuration file
policy/ intentions/ gate policy per chief, KPI intentions
release/            backfill declarations
regression/         the regression manifest
compose*.yml        live Temporal tier and the isolated acceptance Temporal
docs/               architecture (Mermaid), release management
tools/              docs snapshot and Mermaid checker
tests/              unit, functional, integration, acceptance
```
