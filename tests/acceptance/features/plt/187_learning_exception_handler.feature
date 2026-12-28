@UC-PLT-127 @PLT-FS-78 @PLT-F177
Feature: Reactive exception-handler agent and learning error registry

  Scenario: Native Temporal Schedule and search attributes register before first tick
    Given Temporal namespace "agentops" has no exception-handler schedule or custom search attributes
    When the orchestrator bootstrap reconciles exception-handler resources
    Then search attributes "ExceptionSignature", "ExceptionClass" and "IncidentIssue" are registered before use
    And Temporal Schedule "exception-handler-15m" exists in "agentops" with interval "15m" and overlap policy "SKIP"

  Scenario: Analyzer tick is strictly idempotent for the same time window
    Given the analyzer processed window "2026-12-28T06:00Z..2026-12-28T06:15Z" with persisted watermark
    When the same window is re-executed
    Then no new GitHub issue is opened
    And no duplicate comment is posted and registry counts remain unchanged

  Scenario: One open GitHub issue per signature and comment on recurrence
    Given a normalized "infra/resource" disk-full signature occurred 5 times across logs and quarantine
    When the first analyzer tick runs and a later tick observes 3 more occurrences of the same signature
    Then the first tick opens exactly 1 GitHub issue for that signature instead of 5 duplicates
    And the later tick posts 1 update comment on that existing open issue with total count 8 and updated last-seen time

  Scenario: Existing open card or issue is linked instead of opening a duplicate
    Given an open issue already tracks the vulnerability-DB preflight signature for family "DEN"
    When a tick ingests 4 new failures with that signature
    Then the agent comments on or links the existing tracker entry
    And no second issue is created

  Scenario: Proposal issue is filed in owning family repo, labeled, anonymised and customer-readable
    Given a "code defect" signature owned by family "DEN" and a "code defect" signature owned by family "PLT"
    When the analyzer files proposals using the orchestrator GitHub App identity
    Then the "DEN" proposal is filed in the configured "DEN" repository with labels "exception-proposal" and "family:DEN"
    And the "PLT" proposal is filed in "COPUR/chief-orchestrator" with labels "exception-proposal" and "family:PLT"
    And each issue body contains problem, counts with first and last seen, classification, proposed fix and acceptance criteria
    And no issue body contains personal names, locations, absolute paths, hosts, ports, container names or workflow IDs

  Scenario: Transient errors get backoff with no issue and test-pollution is isolated
    Given a tick ingests 4 transient "Retry-After" rate-limit retries and 12 failures from "stub" and "it-den" test queues
    When the analyzer classifies the window
    Then the transient cluster receives bounded retry/backoff policy and opens 0 GitHub issues
    And the test-queue failures are separated as "test-pollution" rather than mixed into live defects

  Scenario: Proposals require Engineering Lead approval and never notify the owner directly
    Given the analyzer drafts a proposal for a non-transient "code defect" using the business-analyst drafter role
    When the proposal is filed as a family-repo GitHub issue
    Then its governance state is pending Engineering Lead approval and no order is dispatched or merged
    And zero direct proposal notifications are sent to the owner

  Scenario: Rework escalation distinguishes capability gaps from spec defects
    Given a fix PR fails a quality gate
    When the failure cause is a sound spec needing stronger implementation versus an input/spec defect
    Then a sound-spec gate failure escalates to a more capable configured agent role
    And an input/spec defect routes back to refine the order and specification before re-dispatch

  Scenario: Verdicts persist in search attributes and registry; fixed recurrence turns gate red
    Given a signature is recorded with Temporal search attributes and durable registry status "fixed" in the regression manifest
    When that signature recurs in a subsequent window
    Then the analyzer updates durable search attributes and registry counts
    And the regression gate turns red until a new fix and green regression test land

  Scenario: Pre-schedule guard, pre-provider card check and async heartbeat subprocess prevent waste
    Given an invalid key "PLT-0", a syntactically valid missing key "PLT-9999", and a slow Gate A provider subprocess
    When each enters execution
    Then "PLT-0" is rejected pre-schedule before any workflow starts
    And "PLT-9999" quarantines at attempt 1 before any provider call with 0 model calls
    And the async provider subprocess sends heartbeats and terminates cleanly on timeout or cancellation

  Scenario: Turkish daily summary reports counts and status report renders cleanly
    Given a completed tick with classified clusters and an active Gate A provider child process
    When the Turkish daily summary and status report render
    Then the daily summary outputs concise Turkish counts by class and issues opened or updated
    And ANSI codes are stripped, WARN/ERROR lines are grouped in human-readable Turkish, and Gate A renders as "Gate A kontrolü"
