@PLT-275 @gate-b-production
Feature: Production Gate B autonomous merge, post-merge deploy, revert protection, and telemetry

  Background:
    Given Gate B production merge runs autonomously in Temporal namespace "agentops"
    And production mode is the default with no dry-run or baseline mode

  @happy @schedule
  Scenario: Boot idempotently ensures the gate-b-merge Temporal schedule across configured repos
    Given the orchestrator worker boots with configured family repositories and COPUR/chief-orchestrator
    When ensure_gate_b_merge_schedule runs at boot
    Then Temporal Schedule "gate-b-merge" is ensured with 10-15 minute interval and overlap policy SKIP
    And draft PRs are excluded from the scan

  @negative @paused
  Scenario: Config pause pauses Gate B without falling back to dry-run
    Given Gate B config sets paused=true
    When the Gate B production sweep executes
    Then the sweep exits with mode "paused" and performs zero merges and zero dry-run writes

  @happy @merge @idempotency
  Scenario: GitHub App merges a PR iff all gates pass on the exact head SHA with independent audit
    Given open non-draft PR #210 on "COPUR/daily-ev-news-agent" at SHA "aaa111" is off holds
    And CI is green, an independent non-author non-chief audit matches SHA "aaa111", bundle and module coverage are >= 85%, manifest is intact, Gherkin and dependency adoption pass, open BLOCKERs are 0, and PR is mergeable
    When Gate B production merge evaluates PR #210 twice on SHA "aaa111"
    Then pre-merge SHA re-check confirms "aaa111", GitHub App merges PR #210 once, and the second pass is an idempotent replay
    And merged status, mode, SHA, gates, and reasons are logged to append-only JSONL, PR comment, and Kaneo

  @negative @audit @holds @gates
  Scenario: Missing independent audit, pending CI, low coverage, or held orchestrator PRs block merge
    Given PR #146 on "COPUR/chief-orchestrator" is on the configured hold list
    And PR #211 is missing an independent non-author audit marker for its head SHA
    When Gate B production merge evaluates both PRs
    Then PR #146 is logged as "held" with reason "held_pr" and not merged
    And PR #211 is logged as "blocked" with reason "independent_audit_missing" and routed to rework escalation without bypassing gates

  @happy @deploy @revert
  Scenario: Orchestrator merge deploys main and restarts workers, opening a revert PR on failed health check
    Given PR #212 on "COPUR/chief-orchestrator" passes all Gate B checks and merges at SHA "bbb222"
    When post-merge deploy and worker restart run and the health check fails
    Then a revert PR is opened for SHA "bbb222" and an alert is sent with zero force-push

  @happy @telemetry
  Scenario: Deploy Telegram 15m and daily telemetry reports mode from log and schedule state with counts and reasons
    Given append-only Gate B JSONL logs contain merged, blocked, held, and error entries
    When deploy/vm/gate_b_telemetry renders 15m and daily Turkish summaries
    Then mode is derived from log and schedule state (never filename) and includes counts and reasons
