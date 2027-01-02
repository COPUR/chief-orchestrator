@ORCH-79 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-79 @kaneo-backlog
Feature: Rex, Tailscale, and agy orchestrator session stack blueprint and owner install gate
  As the platform owner and PLT chief
  I want a verified docs-only blueprint and template pack adapting the Rex, Tailscale, and agy session stack
  to our Gemini chiefs, Temporal workflows, Kaneo boards, Telegram bridge, and Gate A/B rules
  So that phone-driven remote session handling, BIAN-compliant Java 25 Chatlon validation, and owner
  decisions D1-D5 are ready for review while zero installation runs before explicit owner approval.

  @happy @temporal
  Scenario: Read-only blueprint, Mermaid architecture, templates, Turkish summary, and D1-D5 pass Temporal verification
    Given the single config loader provides "rex_stack_blueprint" with zero network calls and "install_loop_started" false
    And "docs/blueprints/rex-tailscale-agy/README.md" documents read-only Rex, agy, and Tailscale verification, a Mermaid architecture diagram, a zero-open-firewall-port hardening checklist, an operational runbook, gaps and owner decisions "D1" through "D5", and the "Chatlon" Java 25 Spring Boot and PostgreSQL BIAN validation slice
    And "docs/blueprints/rex-tailscale-agy/OZET.tr.md" provides the complete Turkish executive and technical summary
    And "docs/blueprints/rex-tailscale-agy/templates/" provides "init.lua", "agy-hooks.json", "chief-status-SKILL.md", and "gate-guard.py"
    When the Temporal "RexStackBlueprintWorkflow" verifies and stores the blueprint audit pack
    Then it records a deterministic SHA-256 blueprint pack and hash-chained local audit entry within I/O budget
    And stage 6 install and validation loop status remains "not_started" pending owner approval

  @negative @blueprint
  Scenario: Blueprint verifier and gate-guard template fail closed on open firewall ports, missing templates, Go validation slice, or premature install
    Given a candidate blueprint tree containing a public "0.0.0.0" bind or "ufw allow", missing a required template or decision "D1"-"D5", replacing Java 25 "Chatlon" BIAN rules with Go, or marking the install loop as started
    When the blueprint verifier and "gate-guard.py" inspect the candidate inputs
    Then every violation fails closed with an explicit machine-readable error code and writes no partial state

  @negative @approval-gate @security
  Scenario: Owner install-approval gate blocks installation and validation loop until human owner approves D1-D5
    Given a verified blueprint pack while "require_owner_approval_for_install" is true and "allow_install_execution" is false
    When an actor attempts to authorize installation before owner lift, omits any of "D1"-"D5", uses self-approval or a model approver, supplies a stale digest, lacks RBAC permission, tampers with stored artifacts, or breaches the I/O budget
    Then every unauthorized or unsafe action fails closed with an explicit error

  @idempotency
  Scenario: Re-verifying the Rex, Tailscale, and agy blueprint for the same pack identifier is deterministic and idempotent
    Given a completed and stored Rex stack blueprint verification pack
    When the same pack identifier is verified again against the unchanged blueprint tree
    Then it returns "idempotent_replay" true with the identical "blueprint_sha256" and appends zero duplicate files or audit entries
