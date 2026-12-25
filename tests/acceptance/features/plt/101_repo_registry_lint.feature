@PLT-169 @UC-PLT-65 @PLT-FS-16 @PLT-F101
Feature: Repo Registry and Draft-Time Lint
  As the platform orchestrator
  I want every card prefix and family mapped to its allowed target repositories
  So that misrouted drafts are rejected at draft time.

  Scenario: Accept canonical prefix and family repository mappings
    Given the repo registry with LP, LEND, ELMS, CBDC, OPF, and PLT mappings
    When target repositories are linted for each family
    Then all canonical mappings pass

  Scenario: Reject wrong target repository at draft time
    Given an LP-10 card targeting COPUR/enhanced-loan-management
    When repo lint runs
    Then the draft is rejected with a clear mismatch reason

  Scenario: Load additional family mappings from config/orchestrator.yaml repos
    Given config/orchestrator.yaml defines CON and MSF repos
    When the repo registry is built from config
    Then CON and MSF target repos are accepted

  Scenario: Unknown family or prefix fails closed
    Given a card with unknown prefix ZZZ-1
    When repo lint runs
    Then the draft is rejected fail-closed
