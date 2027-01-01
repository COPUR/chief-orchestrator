@ORCH-84 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-84 @UC-PLT-01 @PLT-FS-01 @PLT-F01 @kaneo-backlog
Feature: Gemini task intake in the Linux VM where Gemini drafts cards and orders, EL validates, and the orchestrator dispatches
  As the platform owner
  I want Gemini in the Linux VM agent-host to draft Kaneo cards, short ORDERS v2 files, and 7-segment readable Temporal workflow IDs from the BA mapping chain, with EL validation before ORCH-82 routed VM dispatch
  So that work-item creation no longer consumes EL drafting tokens while approvals, gates, merge, and deploy remain strictly with EL and owner.

  @happy @temporal @orch-82-link
  Scenario: Gemini drafts card and short order in the Linux VM, EL approves, and Orchestrator dispatches via ORCH-82
    Given "vm_task_intake.enabled" is enabled and linked to ORCH-82 routed VM chief order dispatch and ORCH-81 per-family Temporal namespaces
    When the Temporal "VmGeminiTaskIntakeWorkflow" drafts a task from a valid BA mapping chain for family "PLT"
    Then the draft enters "DRAFT_PENDING_EL_VALIDATION" with a 7-segment business-readable workflow ID, masked Kaneo card spec, COSMIC CFP size, and zero order files materialized before approval
    When an EL actor with role "lead" distinct from the draft author signals approval on the workflow
    Then the short ORDERS v2 file and card spec are atomically materialized, the Kaneo card hook records the masked draft, and ORCH-82 dispatches the approved order in namespace "fam-plt" on queue "chief-plt"

  @happy @default-off
  Scenario: Default-off task intake flag blocks live drafting and dispatch until explicitly enabled
    Given the single config loader defaults "vm_task_intake.enabled" to false
    When a Linux VM Gemini task intake draft is requested
    Then the request fails closed as disabled without invoking Gemini CLI or writing any draft or order file

  @negative @separation-of-duties @fail-closed
  Scenario: Unapproved dispatch, non-EL approval, self-approval, or forbidden merge/deploy directives fail closed
    Given a Linux VM task intake draft that is pending or rejected by EL, validated by a non-lead role or the same drafting actor, missing BA chain fields, or requesting auto-approve, auto-merge, or auto-deploy
    When the task intake stage evaluates the request
    Then it fails closed with an explicit error, materializes zero order files, never invokes ORCH-82 VM dispatch, and leaks zero secrets

  @idempotency
  Scenario: Retrying Gemini drafting, EL validation, or Orchestrator dispatch is idempotent
    Given a Linux VM task intake item already drafted, approved by EL, or dispatched under an explicit attempt key
    When the same stage runs again with identical parameters
    Then it returns "idempotent_replay" true without creating duplicate drafts, Kaneo cards, order files, or VM dispatches
