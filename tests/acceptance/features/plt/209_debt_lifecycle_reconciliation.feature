@debt-lifecycle @regression
Feature: Gate debt lifecycle reconciliation so stale, duplicate and superseded debt stops escalating forever

  Debt is created by Gate A and Gate B and was almost never closed, so every family kept
  escalating. A Temporal Schedule reconciles debt: it resolves debt whose source PR merged
  (after checking the merge landed) or closed, links identical findings as duplicates, and
  resolves findings a later gate pass no longer reports. Escalation only sees debt still open
  after reconciliation, capped at 3 per dispatch.

  Scenario: Debt on a merged source PR is resolved after the merge is confirmed landed
    Given open Gate B debt whose source PR is merged and the merge commit is on the default branch
    When the debt reconciliation runs in apply mode
    Then the debt is resolved with reason "source_pr_merged" and an audit record is kept

  Scenario: A merged source PR whose merge did not land keeps its debt open
    Given open Gate B debt whose source PR is merged but the merge commit is not on the default branch
    When the debt reconciliation runs in apply mode
    Then the debt stays open and the audit records "merge_not_landed"

  Scenario: Debt on a closed unmerged source PR is resolved
    Given open Gate B debt whose source PR is closed without merging
    When the debt reconciliation runs in apply mode
    Then the debt is resolved with reason "source_pr_closed"

  Scenario: Identical findings in one family keep one canonical debt
    Given several open debts in one family with the same repo, rule, file and normalized message
    When the debt reconciliation runs in apply mode
    Then one canonical debt stays open and the others are linked to it as duplicates

  Scenario: A finding a later gate pass no longer reports is resolved
    Given open Gate B debt for a finding that a later Gate B decision on the same PR does not report
    And open Gate A debt for a card that a later Gate A approval passed
    When the debt reconciliation runs in apply mode
    Then both debts are resolved with reason "no_longer_reported"

  Scenario: Dry-run and repeated runs are safe
    Given open debt that reconciliation would resolve
    When the debt reconciliation runs in dry-run mode
    Then no debt changes status and the audit records the planned actions
    And running apply twice resolves each debt only once

  Scenario: Escalation only considers debt still open after reconciliation
    Given a family whose open debt was resolved by reconciliation except for real open findings
    When debt is selected for the family's next dispatch
    Then only debt still open is considered and at most 3 items are attached
