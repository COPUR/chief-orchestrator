# 5. Deployment

## 5.1 Today (what runs on the owner's Mac)

```mermaid
flowchart TB
  subgraph mac["Mac host"]
    subgraph la["launchd (legacy adapter, darwin only)"]
      lden["com.copur.chief-orch.den<br/>worker on chief-den"]
      lcve["com.copur.chief-orch.security-cve<br/>worker on security-cve"]
    end
    subgraph dd["Docker Desktop"]
      t["chief-orch-temporal + UI<br/>7233, 8233"]
      at["chief-orch-acc-temporal<br/>7243 (acceptance only)"]
      pg[("kaneo-postgres")]
      k["kaneo"]
      m["24 kaneo-agent-mcp<br/>7100-7124"]
      r["github-runners<br/>4 repo-scoped, label copur-free"]
    end
    kc["keychain"]
  end
  lden --> t
  lcve --> t
  t --- pg
  k --- pg
  m --> k
  lden -. "reads tokens" .-> kc
```

* The two LaunchAgents are the only launchd jobs this project is allowed (`com.copur.chief-orch.*`). They run from a runtime
  worktree that merges `feature/launchd-workers` and `feature/shift-left-cve`, not from `main` (process type Standard, Nice 5).
* `github-runners` are repo-scoped Linux containers with a cap of four runners; this repo needs one registered before its
  workflow in `.github/workflows/ci.yml` can run (see the root README).

## 5.2 Target: services plus choreography (feature/platform-services, not switched over)

Owner's rule (9 Dec 2026 10:23): the orchestration is platform-independent. Every part is a container service; services
never call each other. They interact only through Temporal workflows, signals and schedules and the append-only event store.
OS-specific code lives only behind the platform adapter.

```mermaid
flowchart TB
  subgraph img["One OCI image (deploy/Dockerfile): python -m orchestrator.service run NAME"]
    sden["den: worker on chief-den"]
    scve["security-cve: worker on security-cve"]
    srel["release: worker on release (off)"]
    sjan["janitor: worker on janitor (off)"]
    sweb["web: GUI 127.0.0.1:8765 (opt-in)"]
  end
  subgraph ad["Platform adapter (platforms/)"]
    ab["base.py: interface, guard rule"]
    ad1["darwin.py: sysctl, keychain"]
    ad2["linux.py: /proc, env or files"]
    ad3["container.py: cgroup v2, /run/secrets"]
  end
  lau["launchd.py: optional legacy adapter, darwin only"]
  t["temporal"]
  sden --> t
  scve --> t
  srel --> t
  sjan --> t
  sweb --> t
  sden --> ab
  ab --> ad1
  ab --> ad2
  ab --> ad3
  lau -. "runs the same entrypoints as host processes" .-> sden
```

* Same code runs under Docker Compose (`deploy/compose.yaml`, profiles: den and security-cve essential; release, janitor and
  gui opt-in), Kubernetes (`deploy/k8s/base`, kustomize) or as a host process.
* Hardening in the image and compose file: non-root uid 10001, `cap_drop: ALL`, `no-new-privileges`, tmpfs HOME, pinned
  base image and tools with `deploy/tools.sha256`, secrets mounted at `/run/secrets` and never in argv, files or images.
* The core never imports an OS-specific module; a subprocess test enforces it. `launchd.py` and `bin/launchd.sh` are kept as an
  optional adapter, and no new launchd job is ever added.
* **Switch-over has not happened.** It needs: container `den` and `security-cve` healthy and polling the real queues, then
  `bin/launchd.sh uninstall` (plist backups kept). It is pending the owner's answers on the running-image scan source and the
  Kaneo read path (tracked as EL-45).

## 5.3 Environments at a glance

| Tier | Runs | Where it is defined | Status |
|---|---|---|---|
| Temporal control plane | `chief-orch-temporal`, UI | `compose.yml` | live |
| Acceptance Temporal | `chief-orch-acc-temporal`, 7243 | `compose.acceptance.yml` | live (tests only) |
| Workers | launchd processes | runtime worktree | live |
| Workers as container services | `deploy/compose.yaml` | `feature/platform-services` | built, not switched over |
| Kubernetes base | `deploy/k8s/base` | `feature/platform-services` | built, not deployed |

## Intake services (`deploy/intake/`, opt-in)

`deploy/intake/compose.yaml` defines `intake-worker` (Temporal worker on queue `intake`) and `intake-http` (webhooks and MCP,
published on host `127.0.0.1:8770` only) with the platform-services hardening (uid 10001, `cap_drop: ALL`,
`no-new-privileges`, external network `agent-squads_default`, secrets passed as `CHIEF_SECRET_*` environment). Both sit behind
profile `intake`, so nothing starts by default; no launchd job is involved. Image: `deploy/intake/Dockerfile`.
