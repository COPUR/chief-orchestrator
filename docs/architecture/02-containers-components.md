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
