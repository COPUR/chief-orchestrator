# 2. Containers and components (C4 levels 2 and 3)

## 2.1 Containers (level 2)

```mermaid
flowchart TB
  subgraph host["Mac host (Docker Desktop + native processes)"]
    subgraph tc["Temporal tier (compose.yml, in this repo)"]
      tsrv["chief-orch-temporal<br/>127.0.0.1:7233, namespace agentops"]
      tui["chief-orch-temporal-ui<br/>127.0.0.1:8233"]
    end
    subgraph acc["Acceptance tier (compose.acceptance.yml, in this repo)"]
      atsrv["chief-orch-acc-temporal<br/>127.0.0.1:7243"]
    end
    wden["Worker on chief-den<br/>(launchd today)"]
    wcve["Worker on security-cve<br/>(feature/shift-left-cve)"]
    web["Web GUI 127.0.0.1:8765<br/>opt-in"]
    pg[("kaneo-postgres<br/>kaneo DB, temporal DB, chief_release")]
  end
  kaneo["kaneo"]
  mcp["kaneo-agent-mcp<br/>7100-7124"]
  github["github"]
  tsrv --- pg
  wden -- "polls chief-den" --> tsrv
  wcve -- "polls security-cve" --> tsrv
  web -- "reads workflows" --> tsrv
  web -- "reads events" --> pg
  wden -- "read-only SQL: cards" --> pg
  wden -- "gh, read-only" --> github
  mcp --> kaneo
  kaneo --- pg
  tui --- tsrv
```

* The Temporal server and UI are the only containers defined by `compose.yml` on `main`. Workers are native Python processes
  (`bin/worker.sh`, or the launchd LaunchAgents `com.copur.chief-orch.den` and `.security-cve` that run from a separate runtime
  worktree). Moving the workers into containers is `feature/platform-services` and is **not switched over**.
* Live task queues (verified against the live Temporal on 9 Dec 2026 12:09 Dubai): `chief-den` has one poller, `security-cve`
  has one poller; `release` and `janitor` have none. Schedules: `den-sweep` and `cve-rescan` are unpaused,
  `artifact-steward-nightly` is paused.
* Only DEN is enabled in `config/orchestrator.yaml`; the other chiefs (CON, OPF, MSF, LEND, CBDC, PLT) are listed with
  `enabled: false`, so no `chief-<slug>` queue other than `chief-den` is served.

## 2.2 Components of the worker (level 3, `main`)

```mermaid
flowchart LR
  subgraph wf["Workflows (determinism-safe, no I/O)"]
    chief["workflows.py<br/>ChiefWorkflow, CardWorkflow, PrGateWorkflow,<br/>SweepWorkflow, TddGateProgram,<br/>SecurityProgram, PolicyProgram"]
    rel["release_wf.py<br/>RepoLane, BuildPackage"]
    can["canary.py<br/>CanaryProbeWorkflow on chief-den-canary"]
  end
  subgraph act["Activities (all side effects)"]
    acts["activities.py"]
    gates["gates.py<br/>TDD gate, policy, secret scan"]
    zs["zerosec.py<br/>foxguard, SBOM, agent-config"]
    rg["releasegate.py<br/>release declaration gate"]
    cvd["cvedetector.py<br/>runtime CVE view"]
    lim["limiter.py<br/>heavy slots"]
  end
  subgraph rm["Release management"]
    ev["events.py<br/>hash-chained event store"]
    ing["ingest.py"]
    exp["export.py"]
    pk["packages.py"]
    dv["diffverify.py"]
    rl["release.py"]
  end
  subgraph gui["Web GUI"]
    w["web.py"]
    a["auth.py<br/>PBKDF2 or OIDC PKCE, roles"]
    d["decisions.py<br/>one seam for every access decision"]
  end
  cfg["config.py<br/>the single configuration loader"]
  mk["mask.py<br/>token masking"]
  chief --> acts
  acts --> gates
  acts --> zs
  acts --> rg
  rel --> rl
  rl --> pk
  rl --> dv
  rl --> lim
  ing --> ev
  rl --> ev
  ev --> exp
  w --> a
  w --> d
  w --> ev
  cfg -.-> acts
  cfg -.-> w
  cfg -.-> rl
  mk -.-> acts
```

| Module | Responsibility |
|---|---|
| `config.py` | The only place that reads `config/orchestrator.yaml` and `CHIEF_*` environment overrides; defaults and validation live here |
| `workflows.py` | Temporal workflows; side effects only through `activities.py` |
| `activities.py` | `gh` (read-only), read-only Kaneo SQL, order files, decisions under `var/` |
| `gates.py`, `zerosec.py`, `releasegate.py` | The merge-gate checks (TDD, secrets, policy, security, release declaration) |
| `events.py`, `ingest.py`, `export.py`, `packages.py`, `diffverify.py`, `release.py`, `release_wf.py` | Release management (see [release-management.md](../release-management.md)) |
| `limiter.py` | Global heavy-job slots; capacity comes from `mac_guard` |
| `auth.py`, `web.py`, `decisions.py` | Web GUI authN, RBAC, CSRF, and the audit seam |
| `kpi.py` | Measured KPIs of this repo's own TDD rules; writes `var/kpi.json` |
| `acctemporal.py`, `accworker.py` | The isolated acceptance Temporal and its worker |

## 2.3 Components that exist only on feature branches

| Component | Branch | What it adds |
|---|---|---|
| `kaneo_assign.py` | `feature/kaneo-assign-only` | Assign-only Kaneo client: allowlist of two operations, expected-owner check, hash-chained audit |
| `platforms/` (`base.py`, `darwin.py`, `linux.py`, `container.py`), `service.py`, `health.py` | `feature/platform-services` | Platform adapters and one service entrypoint for container, Kubernetes or host |
| `launchd.py`, `workerboot.py` | `feature/launchd-workers` | LaunchAgents for the workers (the legacy adapter) |
| `cverescan.py`, `cve_schedule.py`, `rescan_worker.py`, `rescan_workflows.py`, `shiftleft.py` | `feature/shift-left-cve` | Nightly CVE rescan, shift-left pre-push gate |
| `steward/` | `feature/disk-janitor` | Artifact Steward: event-driven artifact lifecycle deletion |
| `aaa/` | `feature/agent-aaa` | Agent identities, RBAC, hash-chained IAM audit (audit mode) |

## 2.4 Multi-source intake and reports (this branch → `main` with PR `feature/multi-source-intake`)

Ali, 9 Dec 2026 13:38 and 13:45 Dubai: work comes in from Kaneo, Jira, Figma, a chat panel and an MCP server, and reports go
out through pluggable sinks. Everything runs as container services (`deploy/intake/compose.yaml`, opt-in profile `intake`)
talking only through Temporal; no launchd. Every source and every external sink is **disabled by default** and Phase 0
dry run applies (`intake.dry_run: true`).

```mermaid
flowchart LR
  subgraph srcs["Sources (SourcePort 1.0)"]
    kaneo["kaneo<br/>read-only SQL via kaneo-postgres"]
    jc["jira-cloud<br/>JQL poll + HMAC webhook"]
    fa["figma-api<br/>comments, versions, Ready for dev + passcode webhook"]
    chat["web.py chat panel<br/>session + CSRF + intake.submit"]
    mc["mcp-clients<br/>stdio or 127.0.0.1:8770/mcp, hashed tokens"]
  end
  subgraph ih["intake-http container (server.py)"]
    srv["server.py<br/>webhooks, MCP streamable HTTP, healthz"]
    m["mcp.py<br/>5 tools, RBAC default deny"]
    core["core.py<br/>IntakeService, TemporalStarter"]
  end
  subgraph iw["intake-worker container (worker.py) on queue intake"]
    wf["IntakeWorkflow, IntakePollWorkflow, ReportWorkflow"]
    ia["activities.py (intake)<br/>intake_normalize ... intake_mirror_status"]
    st["store.py<br/>items + hash-chained audit"]
    lint["gherkin_lint.py<br/>official Gherkin parser"]
  end
  subgraph sinks["Sinks (SinkPort 1.0)"]
    ss["status write-back<br/>kaneo / jira-cloud / figma-api / store"]
    rs["reports<br/>md + html file, json, email draft, Kaneo/Jira/Figma comment"]
  end
  tsrv["temporal<br/>chief-orch-temporal"]
  ol["ollama<br/>optional, off"]
  jc --> srv
  fa --> srv
  mc --> srv
  srv --> m --> core
  chat --> core
  core -- "start IntakeWorkflow on intake" --> tsrv
  wf --> tsrv
  wf --> ia
  ia --> st
  ia --> lint
  ia -- "intake_poll" --> kaneo
  ia -- "intake_poll" --> jc
  ia -- "intake_poll" --> fa
  ia -- "intake_mirror_status (would_write in dry run)" --> ss
  ia -- "report_deliver" --> rs
  chat -. "refiner" .-> ol
```

| Module | Responsibility |
|---|---|
| `intake/model.py` | Canonical `WorkItem`: stable id, idempotency key, Gherkin + KPI extraction, strict validation (`ready` or `needs_refinement`) |
| `intake/gherkin_lint.py` | Real Gherkin parse (gherkin-official 43.1.0) plus rules: Then required, Given/When required, outlines need Examples, no skip tags |
| `intake/ports.py` | Versioned `SourcePort` / `SinkPort`, plugin `Registry` (built-ins, registry modules, entry points), `build`, `emit` (dry run + report RBAC) |
| `intake/contract_kit.py` | Reusable contract tests every adapter must pass (idempotent poll, no DELETE/PATCH, default-deny webhooks, no secret leak, dry run without I/O) |
| `intake/adapters/kaneo.py`, `jira.py`, `figma.py`, `local.py` | First adapters: Kaneo, Jira Cloud, Figma, chat/MCP sources; store, file, json and email-draft sinks |
| `intake/core.py`, `chat.py`, `mcp.py`, `tokens.py`, `server.py`, `service.py` | Entry points: service API, chat sessions (template refiner, optional local Ollama), MCP JSON-RPC, token minting, HTTP, CLI |
| `intake/activities.py`, `workflows.py`, `worker.py` | Temporal side: activities, the three workflows, the guarded worker builder |
| `intake/store.py`, `vault.py`, `httpclient.py` | Atomic item store with hash-chained audit; secret lookup (file → env via loader → keychain); JSON client with Retry-After backoff |
| `reports/model.py`, `render.py` | Canonical Report built only from records (release log, Kaneo, KPI, CVE sweep, steward audit, journeys); md/html/text renderers |
