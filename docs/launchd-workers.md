# Orchestrator workers under launchd

Ali approved these LaunchAgents on 9 Dec 2026 09:38 (Dubai), and only these. Nothing else is installed in launchd by this repo.

## What runs

One LaunchAgent per **used** task queue, derived from `config/orchestrator.yaml` (the single loader is `src/orchestrator/config.py`):

| Label | Queue | Module | Why it is on |
|---|---|---|---|
| `com.copur.chief-orch.den` | `chief-den` | `orchestrator.worker` | DEN is the only enabled repo: `den-sweep` schedule, `ChiefWorkflow`, release lanes |
| `com.copur.chief-orch.security-cve` | `security-cve` | `orchestrator.rescan_worker` | nightly `cve-rescan` schedule (02:30 Dubai) |

Repos with `enabled: false` (con, opf, msf, lend, cbdc, plt) have no agent and no worker: nothing is scheduled on their queues.
Enabling a repo in the config is the only step needed; `bin/launchd.sh install` then adds its agent.

Each plist: `RunAtLoad`, `KeepAlive {SuccessfulExit: false}`, `ThrottleInterval 30`, `ProcessType Standard`, `Nice 5`, `LowPriorityIO`,
stdout and stderr to `var/log/launchd-<slug>.log`. The environment holds only `PATH`, `PYTHONPATH`, `CHIEF_CONFIG`, the queue
(`CHIEF_QUEUE`, or `CVE_RESCAN_QUEUE` for the rescan worker) and `CHIEF_LOG_FILE`. **No token ever goes into a plist, a log or git**:
PATs are read from the macOS keychain at run time, and every log line passes through `mask`.

**Why not `ProcessType Background`:** it was the first choice, but on the loaded Mac (load average ~55, swap full) macOS gave the
Background worker about 1% of a CPU: 2 s of CPU in 3 minutes, no log line and no poller on the queue. Anything that polls Temporal
must stay scheduled exactly when the Mac is busy, so the agents use `Standard` + `Nice 5` + `LowPriorityIO` (polite, not starved).
Both values are config (`launchd.process_type`, `launchd.nice`).

## The runtime worktree

Workers run from `~/grok-handover/worktrees/chief-orch-runtime`, a detached checkout of a commit whose unit, functional and
integration suites are green, with its own `.venv` built from `requirements.txt`. Developers and chiefs edit other worktrees, so
in-progress edits can never hot-change a running worker. `runtime_root/var` is a symlink to the shared state dir
(`~/grok-handover/chief-orchestrator/var`), so locks (the heavy-job limiter), mirrors, release state and logs are shared.
`bin/launchd.sh install` refuses a runtime worktree that is missing, has uncommitted tracked changes or cannot import the worker modules.

Promoting a new commit: run the suites on it, then

    git -C ~/grok-handover/worktrees/chief-orch-runtime checkout --detach <green-sha>
    bin/launchd.sh restart && bin/launchd.sh status --check && python -m orchestrator.launchd pollers

## Commands

    bin/launchd.sh install [--only SLUG]    write + plutil -lint + bootstrap gui/<uid> + kickstart; idempotent
    bin/launchd.sh uninstall                bootout + remove (our labels only); plists are backed up first
    bin/launchd.sh status [--check]         per worker: state, pid, last exit, runtime sha; --check exits 1 unless all run
    bin/launchd.sh restart                  kickstart -k (bootstrap first if the job is not loaded)
    bin/launchd.sh pollers                  pollers Temporal sees on each used queue (exit 1 if one has none)

A changed plist is backed up to `var/launchd-backups/<label>.plist.<timestamp>` before it is overwritten. `install` also defers
(exit 3) when `mac_guard` says the Mac is under pressure.

## Surviving a restart

1. Mac boots, the user logs in (the keychain unlocks), launchd loads the agents (`RunAtLoad`).
2. Docker Desktop and the Temporal container start **later**. A worker that cannot reach Temporal does not exit: it logs
   `Temporal not reachable (attempt N, retry in Ns)` and retries with backoff 2, 4, 8, ... capped at 60 s
   (`worker.connect`), so there is no crash loop. If a worker does crash, launchd restarts it after the 30 s throttle.
3. Once Temporal is healthy, the workers connect and start polling; the schedules (`den-sweep`, `cve-rescan`) live in Temporal and fire as usual.
4. Logs: launchd owns `var/log/launchd-<slug>.log`; the worker itself keeps it under 5 MiB with copy-truncate and 3 old generations (`worker.log`), and re-points its stdout/stderr at an `O_APPEND` descriptor so truncation never leaves a hole.
5. If Temporal/Docker goes down while a worker runs, the SDK keeps retrying its polls and the worker resumes by itself when Temporal returns (observed live on 9 Dec 2026 10:11 Dubai, when Docker Desktop stopped under the running workers).

## Fit with the dependency-ordered restart runbook (drain, stop, restart, health-checked startup in small batches)

Order: **Docker -> Temporal -> workers**.

- Drain / stop: `bin/launchd.sh status`, then stop the workers first (`launchctl bootout gui/$(id -u)/com.copur.chief-orch.den` and `.security-cve`, or `bin/launchd.sh uninstall` for a long outage), then Temporal, then Docker.
- Start: Docker healthy, then `docker ps` shows `chief-orch-temporal (healthy)`, then workers (they start on their own, or `bin/launchd.sh restart`).
- Health check: `bin/launchd.sh status --check` (state running) **and** `bin/launchd.sh pollers` (a workflow poller on every used queue).
  Start the heavy stacks (dev/demo) only after both pass.

## Tests must not use the real queues

The launchd workers own `chief-den` and `security-cve`. A test worker on the same queue steals real tasks and runs them with test
code. Tests must set their own `CHIEF_QUEUE` (the suites use `it-*` queues) and never start a worker on a real queue.

## Verified live (9 Dec 2026)

- `launchctl print gui/<uid>/com.copur.chief-orch.den` shows `state = running`; a `kill -9` of the worker pid was followed by a
  launchd restart within 1 s (the job had run longer than the 30 s throttle; a crash inside the first 30 s waits for the throttle).
- With Docker/Temporal stopped, a restarted worker logs `Temporal not reachable (attempt 1, retry in 2s)`, then 4 s, 8 s, ... and stays alive.
- A LaunchAgent update (`install` after a plist change) backs up the old plist, boots the job out, **waits until launchd has forgotten it**,
  then bootstraps (retrying `Input/output error 5`): bootstrapping straight after bootout failed once under load.
