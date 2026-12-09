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

**Family merge gate (Ali approved 9 Dec 2026 18:41 Dubai).** The architect input is the same rule for every family,
with the family's policy from the single config loader (`merge_gate` in `config/orchestrator.yaml`,
`config.merge_policy`, pure evaluation in `mergegates.evaluate_verdicts`): the repository must be enrolled in that
family; only trusted authors count; a strict verdict line `[<role>] VERDICT: <APPROVE|REQUEST_CHANGES|REJECT> head=<sha>`
counts in a review or comment only for the exact head (a review must also sit on that commit; the older bracket format
still counts in a review on the head); `cicd-devsecops` + 2 BDAT; auth/token/RBAC/secret/CI/gate changes also need
`security` or `technology`; optionally (`require_status`) the CI status `architect-approval-on-head` must be green.
Before a live merge, `merge_execute` posts `[chief-orchestrator] MERGE-GATE: PASS head=<sha>` on the PR, which each
family repository's `architect-approval` workflow audits on push (`merged-via-gate`); a merge without it is flagged.
`config.gate_coverage()` lists configured chief repositories that are not enrolled (empty for the shipped config).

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

## 3.7 Intake: Kaneo card to work item (`intake` queue, Phase 0)

```mermaid
sequenceDiagram
  autonumber
  participant P as IntakePollWorkflow
  participant A as activities.py (intake)
  participant K as kaneo-postgres
  participant I as IntakeWorkflow
  participant S as store.py
  P->>A: intake_poll (kaneo)
  A->>K: SELECT cards of configured projects (read-only transaction)
  A-->>P: canonical WorkItems + cursor
  loop one child per item (id = item id + content key)
    P->>I: IntakeWorkflow
    I->>A: intake_normalize, intake_dedupe
    I->>A: intake_lint_gherkin, intake_check_kpis, intake_validate
    alt no Gherkin or no KPIs
      I->>S: needs_refinement (never dispatched)
    else ready
      I->>A: intake_link_card (the card itself: card_linked)
      I->>A: intake_handoff: would_start_card_workflow on chief-<slug> (recorded, dry_run)
    end
    I->>A: intake_mirror_status: kaneo sink would_write (Kaneo is assign-only, comments refused live)
  end
  P->>A: intake_commit_cursor
```

## 3.8 Intake: Jira Cloud issue (poll or webhook)

```mermaid
sequenceDiagram
  autonumber
  participant J as jira-cloud
  participant H as server.py
  participant A as activities.py (intake)
  participant I as IntakeWorkflow
  J->>H: POST /webhooks/jira (X-Hub-Signature sha256 HMAC)
  H->>H: verify signature, else 401 and audit
  H->>I: start IntakeWorkflow on intake
  Note over A,J: or the poll path: intake_poll runs POST /rest/api/3/search/jql with nextPageToken
  A->>J: acceptance from custom field, description block, or attached .feature (GET only)
  I->>A: lint, KPI check, validate
  I->>A: intake_link_card: would_create_card (not on the assign-only allowlist)
  I->>A: intake_handoff (recorded)
  I->>A: intake_mirror_status: comment + transition = would_write while dry_run
```

## 3.9 Intake: Figma design request

```mermaid
sequenceDiagram
  autonumber
  participant F as figma-api
  participant H as server.py
  participant A as activities.py (intake)
  participant I as IntakeWorkflow
  F->>H: Webhooks V2 FILE_COMMENT or DEV_MODE_STATUS_UPDATE (passcode checked)
  H->>I: start IntakeWorkflow on intake
  Note over A,F: poll path: comments since cursor, versions, file nodes with Ready for dev
  A->>F: GET /v1/images (export URL only, nothing downloaded)
  I->>A: validate: a "#chief <family>" comment with Gherkin + KPIs is ready, a bare frame is needs_refinement
  I->>A: intake_mirror_status: reply on the comment thread = would_write while dry_run
```

## 3.10 Intake: chat panel in the web GUI

```mermaid
sequenceDiagram
  autonumber
  actor U as release manager
  participant W as web.py
  participant C as chat.py
  participant S as core.py
  participant I as IntakeWorkflow
  U->>W: POST /api/intake/chat (session cookie + X-CSRF-Token, role needs intake.submit)
  W->>C: turn: template refiner fills the draft
  C-->>U: next question until title, family, Gherkin and KPIs are present
  U->>W: POST /api/intake/confirm with confirm true (browser confirm dialog)
  W->>S: submit (validated, stored)
  S->>I: start IntakeWorkflow on intake (TemporalStarter)
  I-->>S: handed_off or needs_refinement in the store, shown in the panel
```

## 3.11 Intake: MCP agent

```mermaid
sequenceDiagram
  autonumber
  participant G as mcp-clients
  participant H as server.py
  participant M as mcp.py
  participant S as core.py
  participant I as IntakeWorkflow
  G->>H: POST /mcp initialize (no auth needed), Origin must be loopback
  G->>H: tools/call submit_work_item with Authorization Bearer token
  H->>M: token hash looked up in the registry (constant-time compare)
  M->>M: role check per tool (default deny, audited)
  M->>S: submit
  S->>I: start IntakeWorkflow on intake
  G->>H: tools/call get_work_item_status (intake.read)
```

## 3.12 Reports out through sinks

```mermaid
sequenceDiagram
  autonumber
  participant R as ReportWorkflow
  participant A as activities.py (intake)
  participant D as reports/model.py
  participant K as sinks
  R->>A: report_build (audience engineering_daily, po_weekly or stakeholder_weekly)
  A->>D: numbers only from records, missing source = value null + reason (never estimated)
  A->>D: role check: report.engineering, report.po, report.stakeholder
  R->>A: report_deliver
  A->>K: file and json written locally, email draft .eml only (never sent), Kaneo/Jira/Figma comment = would_write
```
