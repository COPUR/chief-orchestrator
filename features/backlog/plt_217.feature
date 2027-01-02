@PLT-217 @UC-PLT-101 @PLT-FS-52 @PLT-F146 @mvp-1 @regression @kaneo-backlog
Feature: Function-scoped targeted fix workflow with AST diff enforcement
  As the platform engineering lead
  I want single-symbol targeted fixes to prove a failing test first, restrict production edits strictly to the named symbol and allowlisted helpers via Python AST diff verification, halt and request a normal card on scope creep, and surface red regressions via draft PR and card comments
  So that localized bug fixes land quickly without scope creep, weakened tests, or silent verification failures

  Scenario: Single-function fix proves red test first, stays in scope, and passes full regression
    Given targeted-fix card "PLT-370" names symbol "parse_outcome" with an empty helper allowlist
    When the workflow records a failing test first, edits only "parse_outcome", and passes full regression and gates
    Then the AST scope check passes green and opens one verified pull request for "PLT-370"

  Scenario: Fix touching target method and an allowlisted helper passes scope check
    Given targeted-fix card "PLT-371" names "RetryPolicy.next_delay" and allowlists helper "_clamp_seconds"
    When the fix commits a red-first test and edits only "RetryPolicy.next_delay" and "_clamp_seconds"
    Then the AST scope check passes green and full regression runs under normal gates

  Scenario: Edit spilling into an unlisted sibling function stops and asks for a normal card
    Given targeted-fix card "PLT-372" names "normalize_key" with an empty helper allowlist
    When the proposed production diff also modifies sibling function "build_dispatch_payload"
    Then the workflow stops immediately, blocks push, and posts one comment on "PLT-372" asking for a normal card

  Scenario: Missing red-first test proof or red regression fails the gate visibly
    Given targeted-fix card "PLT-373" names symbol "validate_cursor"
    When an attempt edits "validate_cursor" without pre-fix failing test proof or leaves regression red
    Then verification fails closed and reports failure via draft-PR and card comment handling
