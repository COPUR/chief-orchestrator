@PLT-67 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-67 @UC-PLT-42 @PLT-FS-07 @PLT-F50 @kaneo-backlog
Feature: Immutable 20-repository inventory of 96 historical unreviewed main-branch commits (PLT-67)
  As the platform owner
  I want all 96 historical unreviewed (PR-less) main-branch commits across the 20 EV PnC repositories inventoried with repository, short and full commit SHA, UTC+3 timestamp, author role, subject, and GitHub commit URL without deleting or reverting history
  So that historical commits remain transparently preserved, future direct main commits remain strictly forbidden, incomplete or unverified entries are marked "doğrulanamadı", and DEC-41 closure remains solely with the product owner.

  @happy @inventory-96 @preserve-history
  Scenario: Canonical inventory lists all 96 unreviewed main commits across 20 EV PnC repositories and forbids deletion or silent revert
    Given the single config loader provides "legacy_prless_inventory_env" for card "PLT-67" linked to "DEC-41" with "preserve_history" true and "close_dec_card" false
    When "load_canonical_inventory" and "validate_inventory" evaluate the committed 20-repository JSON inventory and markdown dossier
    Then exactly 20 EV PnC repositories and 96 verified PR-less commits match the exact per-repository counts and latest commit prefixes from the 2026-12-03 read-only GitHub scan
    And every entry carries repository, 40-character SHA, 7-character short SHA, UTC+3 timestamp, anonymized author role ("owner"), subject, and GitHub commit URL
    And "evaluate_history_action" approves read-only inventory audit while keeping "DEC-41" open for product-owner closure

  @negative @fail-closed
  Scenario: Deleting or force-pushing history, reverting without separate product-owner DEC approval, closing DEC-41 from an agent, or incomplete records fail closed
    Given the PLT-67 legacy unreviewed commit inventory policy is active
    When a request attempts "delete_commit" or "force_push_rewrite", attempts "revert_via_pr" without an Accepted separate owner DEC card, attempts to close "DEC-41" as a squad agent, or submits an inventory missing repositories/counts or lacking "doğrulanamadı" on unverified rows
    Then validation fails closed with explicit violation codes and mutates zero files

  @idempotency
  Scenario: Re-validating and rendering the 96-commit inventory summary is deterministic and idempotent
    Given the canonical 96-commit inventory dataset and PLT-67 policy
    When "validate_inventory" and "render_inventory_digest" execute repeatedly on identical inputs
    Then every run returns identical 20-repository / 96-commit summaries and mutates zero records

  @documentation @anonymity
  Scenario: Canonical 96-commit markdown inventory and JSON dataset pass completeness and strict personal-identity hygiene
    Given "docs/adoption/plt-67-prless-main-commits-inventory.md" and "docs/adoption/plt-67-prless-main-commits-inventory.json"
    When "validate_inventory_markdown" checks all 20 repositories, total count 96, workflow ID "/plt/legacy-commit-inventory/repo-ci-guardrails/mvp-1/unreviewed-main-commits/v01/inventory-legacy-commits", non-deletion rule, and personal-identity hygiene
    Then validation succeeds with zero missing repositories and zero personal identity leaks
