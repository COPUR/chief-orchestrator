# 3. Sequence diagrams

Each diagram says which parts are implemented in this repo, which are outside it, and which exist only on a feature branch.

## 3.1 Card to agent to PR to merge

Two lanes run side by side. **Lane A** (outside this repo) is what wakes agents today. **Lane B** (this repo, `main`) is the
orchestrator's Phase 0 dry run over the same cards and PRs. Nothing in this repo starts a `CardWorkflow` from a Kaneo event:
it is started by a client call (tests, replay, an operator). There is no webhook; every "event back" is a poll or a Temporal
Update from the chief.

```mermaid
sequenceDiagram
  autonumber
  participant K as kaneo
  participant L as kaneo-task-listener
  participant R as agy-headless-runner
  participant M as kaneo-agent-mcp
  participant G as github
  participant CI as github-runners
  participant S as kaneo-gh-sync
  participant T as temporal
  participant C as CardWorkflow
  participant X as antigravity-chiefs
  Note over K,S: Lane A, outside this repo (live)
  K->>L: card created or assignee_changed (row in kai_task_events)
  L->>R: start the assigned agent (its own HOME, its own MCP server only)
  R->>M: read card, comment, set status (agent identity)
  M->>K: Kaneo API as that agent
  R->>G: push branch, open PR
  G->>CI: run checks on self-hosted runners
  S->>G: poll PRs that name a card key (read-only gh)
  S->>K: PR link and CI roll-up comment on the card
  Note over T,X: Lane B, this repo (Phase 0: dry run, nothing is sent or merged)
  T->>C: start CardWorkflow (client call, not a Kaneo event)
  C->>K: kaneo_card (read-only SQL on kaneo-postgres)
  C->>C: render_spec (EARS requirements, TDD task order)
  C->>X: dispatch: orders file plus gui_lock, send disabled in Phase 0
  X-->>C: chief_report Update with the PR number (or nudge, then escalate after 3 stalls)
  C->>G: pr_snapshot (gh, read-only)
  C->>C: evaluate_ci and evaluate_approvals on the exact head SHA
  par child workflows
    C->>C: TddGateProgram (tdd_gate)
  and
    C->>C: SecurityProgram (security_scan, zerosec_scan)
  and
    C->>C: PolicyProgram (policy_gate)
  end
  C->>C: merge_decision records would_merge or blocked, never runs gh pr merge
  C->>K: kaneo_done records would_move only (no Kaneo write)
```

Merge gate inputs (all must be true): CI green, required architect approvals on the head SHA, TDD gate, security, policy
(including the release declaration), and line coverage at or above 85 %. In Phase 0 the decision is a record under
`var/merge-decisions.dryrun.jsonl` that carries the exact `--match-head-commit` command it would run.

## 3.2 CVE rescan (feature/shift-left-cve)

```mermaid
sequenceDiagram
  autonumber
  participant SC as Schedule cve-rescan (02:30 Dubai)
  participant W as CveRescanWorkflow
  participant A as activities on security-cve
  participant X as antigravity-chiefs
  SC->>W: start on queue security-cve (overlap skipped)
  W->>A: mac_guard (defer the night if the host is not safe)
  W->>A: rescan_targets (policy/cve-rescan.yaml)
  loop each repo and each running image
    W->>A: rescan_repo or rescan_images (mirror, SBOM, fresh DB)
    W->>A: rescan_diff against last run and .security/cve-baseline.json
    alt new HIGH or CRITICAL
      W->>A: write_fix_spec
      W->>X: dispatch fix order (dry run: orders file)
      W->>A: escalate to the Engineering Lead
    end
  end
  W->>A: record_rescan (report under var/)
```

## 3.3 Release management

```mermaid
sequenceDiagram
  autonumber
  participant PR as merged chief PR
  participant I as ingest.py
  participant E as event store (chief_release)
  participant L as RepoLane
  participant B as BuildPackage
  participant H as limiter.py heavy slot
  participant GUI as web GUI
  PR->>I: label feature:ID:change or .release/feature.yaml
  I->>E: FeatureAdded, FeatureChanged, FeatureRemoved (idempotent per PR and feature)
  GUI->>E: PackagePlanned, FeaturePaused, FeatureReplayed, FeatureRolledBack (release-manager only)
  L->>B: next item for one repo, on queue chief-#lt;slug#gt;
  B->>E: rel_build: package = projection of the featureset per MVP
  B->>H: rel_regress: acquire slot (capacity from mac_guard)
  H-->>B: cumulative cross-package regression result
  B->>H: rel_verify: differential verification on golden datasets
  B->>E: PackageVerified or PackageRejected (rollback plan on rejection)
  E-->>PR: .release/events.jsonl export, committed with each chief PR
```

The event store is append-only and hash-chained: Postgres (`chief_release` schema, trigger rejects UPDATE and DELETE) or a
JSONL file with the same chain for tests. Lanes of different repos run on different queues and never block each other.

## 3.4 Artifact Steward lifecycle deletion (feature/disk-janitor)

```mermaid
sequenceDiagram
  autonumber
  participant EV as event sources
  participant SW as StewardWatch on queue janitor
  participant ST as steward core (Guard, Ops)
  participant AU as audit store (artifact_steward)
  participant SR as StewardRun
  EV->>SW: PR closed or merged, new head, CI job done (spool), package verified, scanner DB updated
  SW->>SW: steward_poll
  SW->>ST: steward_handle: plan deletions for exactly that lifecycle event
  ST->>ST: Guard: denylist, symlink refusal, pins, clean and pushed worktrees only, mac_guard
  ST->>AU: plan, delete, refusal or failure (hash-chained rows)
  ST-->>SW: report (unknown artifact types are flagged, never deleted)
  SW->>SW: steward_threshold: safety net when free space is low (30 min cooldown)
  SR->>ST: steward_sweep and steward_inventory (nightly 03:30 Dubai, schedule paused until workers run)
  SR->>ST: steward_approve: items that need Ali's approval run only after it
```

The steward refuses every live queue (`chief-*`, `security-cve`, `release`) in code. Docker volumes are always refused.

## 3.5 Acceptance Temporal isolation

```mermaid
sequenceDiagram
  autonumber
  participant P as pytest (acceptance A2)
  participant AT as acctemporal.py
  participant AW as accworker.py
  participant ACC as acceptance Temporal 127.0.0.1:7243
  participant LIVE as live Temporal 127.0.0.1:7233
  P->>AT: ensure() under a session lock, after mac_guard
  AT->>ACC: docker compose up (compose.acceptance.yml, own project, volume and port)
  P->>AW: start worker on chief-acceptance-#lt;pid#gt;
  AW->>ACC: poll the acceptance queue (measure runs use chief-measure-#lt;pid#gt; for their own workers)
  P->>AW: kill the worker mid-run
  P->>AT: restart() to prove resume after a Temporal restart
  AT->>ACC: restart this container only
  AT--xLIVE: RefusedToTouch if the name, port or compose project is a live one
  ACC-->>P: workflow resumes where it stopped
```

Background: on 9 Dec 2026 the acceptance test restarted the live Temporal five times (10:40 to 11:01 Dubai) because it
shared the live container. Ali approved the isolated Temporal at 11:16 (commits `dc15c38`, `1d038a9`). The measurement script
uses `chief-measure-#lt;pid#gt;` for the workers that tests start.
