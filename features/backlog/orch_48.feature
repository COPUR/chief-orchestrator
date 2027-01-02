@ORCH-48 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-48 @dm-sov
Feature: Decision-model public article polish consistency check and stop-order publication gate (DM-SOV 14/14)
  As the Engineering Lead and PLT platform squad
  I want an automated offline article polish verifier and fail-closed stop-order publication gate
  So that both decision-model public articles stay consistent across terms, figure numbering, captions,
  companion links, and Key takeaways, with zero unproven controls stated as done, zero dates or clock
  times, and zero live publication or chief dispatch while the stop order remains active.

  @happy @temporal
  Scenario: Both public decision-model articles pass polish verification and persist an audited report
    Given the single config loader provides "article_polish_gate" with zero network calls and stop order active
    And both decision-model articles use canonical terms, contiguous figure numbering, concise captions, bidirectional companion links, and Key takeaways
    And neither article contains dates, clock times, or unproven controls stated as done
    When the Temporal "ArticlePolishAuditWorkflow" verifies and stores the polish audit pack
    Then it records a deterministic SHA-256 polish report and hash-chained local audit entry within I/O budget
    And live publication and chief dispatch remain blocked while the governance stop order is active

  @negative @polish
  Scenario: Polish verifier fails closed on dates, clock times, unproven done claims, term drift, figure gaps, caption overflow, or broken companion links
    Given an article pair candidate containing a date or clock time, an unproven control stated as done, non-contiguous figure numbering, an oversized caption, drifted terms, missing Key takeaways, or broken companion links
    When the polish verifier evaluates the pair
    Then every violation fails closed with an explicit machine-readable error code and persists no invalid report

  @negative @stop-order @security
  Scenario: Stop-order publication gate blocks live publication and chief dispatch without owner four-eyes lift
    Given a stored polish report while "publication_stop_order_active" is true and "allow_live_publication" is false
    When an actor attempts live publication authorization before the human owner lifts the stop order, uses self-approval, uses a model approver, supplies a mismatched digest, lacks RBAC permission, tampers with stored artifacts, or breaches the I/O budget
    Then every unauthorized or unsafe action fails closed with an explicit error

  @idempotency
  Scenario: Re-verifying the same article pair for the same audit identifier is deterministic and idempotent
    Given a completed and stored article polish report
    When the same audit identifier is verified again with identical article pair inputs
    Then it returns "idempotent_replay" true with the identical "polish_sha256" and appends zero duplicate files or audit entries
