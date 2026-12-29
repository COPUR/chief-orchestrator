@UC-PLT-145 @PLT-FS-96 @PLT-F195 @PLT-276
Feature: Temporal-native owner message intake, truthful status report, and Kaneo lifecycle automation

  Background:
    Given the orchestrator runs Temporal-native workflows in namespace "agentops" with zero new dependencies and no external bot in the loop
    And all activities declare explicit retry, timeout, and heartbeat policies

  @UC-PLT-145 @PLT-FS-96 @PLT-F195 @p0 @intake @happy
  Scenario: Plain owner Telegram text triggers signal-with-start OwnerMessageIntakeWorkflow and replies with receipt and routed outcome
    Given the Telegram bridge receives a plain text message from the allowed owner chat
    When handle_update processes the message
    Then it invokes signal-with-start on OwnerMessageIntakeWorkflow using Temporal history only with zero local message store
    And it replies immediately with "Alındı, #<id>"
    And the workflow classifies the text locally, creates an anonymized Kaneo card routed to the target family or orchestrator, logs zero PII, and replies with the outcome
    And /llm commands continue to route to the LLM controller with auto-wake preserved

  @UC-PLT-145 @PLT-FS-96 @PLT-F195 @p0 @intake @systemd
  Scenario: Telegram bridge systemd unit enforces docker.service ordering and restart backoff
    Given deploy/vm/telegram_bridge/telegram-bridge.service is rendered for installation
    When the unit is inspected and verified with systemd-analyze
    Then it declares After and Wants ordering on docker.service and restart backoff settings

  @UC-PLT-145 @PLT-FS-96 @PLT-F195 @p0 @report @truthful
  Scenario: Truthful status report renders family dispatches, config merge mode, and Sorunlar without false "yok"
    Given Temporal search attributes/memo and Postgres ledger contain family dispatches with model, effort, thinking, and tier, PRs open/merged, done counts, idle durations, debt counts and ages, and Gate A/B failures
    And Gate B merge mode comes from configuration rather than filename
    When TruthfulStatusReportWorkflow runs its child workflow and deploy/vm/status_report/report.py renders the report
    Then every family dispatch shows model, effort, thinking, and tier along with PRs, done, idle duration, debt, and Gate A/B failures
    And when idle > 30m, 0 merges in 6h, stale in-progress > 24h, or failing workflows exist, Sorunlar lists every tripped problem and never outputs "Sorunlar: yok"

  @UC-PLT-145 @PLT-FS-96 @PLT-F195 @p0 @report @healthy
  Scenario: Truthful status report outputs "Sorunlar: yok" only when zero problem triggers are tripped
    Given all active families have idle <= 30m, merges in last 6h > 0, zero stale in-progress cards > 24h, and zero failing workflows
    When deploy/vm/status_report/report.py renders the report
    Then Sorunlar reports "Sorunlar: yok"

  @UC-PLT-145 @PLT-FS-96 @PLT-F195 @p0 @kaneo @lifecycle
  Scenario: Kaneo lifecycle transitions track dispatch, PR open, and merge states automatically
    Given a Kaneo card exists in "to-do"
    When dispatch starts, a PR opens, and the PR merges
    Then KaneoLifecycleWorkflow transitions the card from "in-progress" to "in-review" to "done"

  @UC-PLT-145 @PLT-FS-96 @PLT-F195 @p0 @kaneo @sweep @debt
  Scenario: Kaneo sweep closes merged stale cards, returns orphaned cards to to-do with escalated scored routing debt, and archives duplicates without deleting
    Given a stale in-progress card whose PR is merged, an orphaned in-progress card > 24h with no active workflow, and two duplicate cards
    When KaneoLifecycleWorkflow executes its sweep child workflow
    Then the merged stale card moves to "done" with a comment
    And the orphaned card returns to "to-do" with a comment, a debt record, and escalated higher-tier + thinking scored routing with zero default effort
    And the duplicate card is archived with a comment pointing to the canonical card with zero card deletions
