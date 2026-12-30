@PLT-750 @UC-PLT-750 @PLT-FS-750 @PLT-F-750
Feature: Consolidated runtime per-repo intake config, GitHub source adapter, and trust policy
  Scenario: Per-repo config changes are hash-chained and RBAC-guarded
    Given an authorized operator updates a repo intake config
    When the config store persists the change
    Then an append-only hash-chained audit entry is written
    And unauthorized or missing-CSRF requests are rejected

  Scenario: Untrusted public-repo items fail closed
    Given an external untrusted account opens an issue on a public repo
    When GitHubSource evaluates trust policy
    Then the item is refused and logged in the refusal ledger
    And no order is drafted

  Scenario: Dry-run preview produces zero side effects
    Given dry-run preview is invoked for a configured repo
    When candidate items are evaluated
    Then a structured preview is returned
    And no claim ledger write or Gate A submission occurs

  Scenario: Trusted GitHub item completes Gate A SoD handoff and write-back
    Given a trusted GitHub issue carries required use-case mapping fields
    When the handoff pipeline and write-back sink execute
    Then Gate A enforces separation of duties between drafter and approver
    And status updates write back to GitHub with zero Kaneo I/O
