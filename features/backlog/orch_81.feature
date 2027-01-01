@ORCH-81 @UC-ORCH-BACKLOG @ORCH-FS-BACKLOG @ORCH-F-81 @ADR-027 @kaneo-backlog
Feature: Per-family Temporal namespace routing, running-workflow state hand-off migration, agentops read-only archive, and readable workflow IDs
  As the platform owner
  I want new workflows routed to verified family Temporal namespaces with business-readable workflow IDs,
  running workflows in agentops migrated by atomic state hand-off without lost work or double execution,
  and agentops preserved strictly as a read-only archive
  So that product and orchestrator families run in isolated namespaces with human-readable traceability.

  @happy @routing @workflow-id
  Scenario: New workflows route to verified family namespaces with business-readable workflow IDs while agentops stays read-only
    Given the single config loader provides "namespace_routing_migration" with "agentops_read_only_archive" true
    And target family namespaces such as "orch", "fam-plt", and "fam-den" have verified routing search attributes
    When a new workflow is routed for a family using a 7-segment business-readable workflow ID
    Then the router dispatches it to the family's dedicated namespace and "chief-<family>" task queue
    And read queries against "agentops" remain permitted while new workflow starts targeting "agentops" fail closed

  @happy @migration @temporal
  Scenario: Running workflow in agentops is migrated to its family namespace via state hand-off with zero lost work and zero double execution
    Given a running workflow in "agentops" holding durable checkpoint state
    When the Temporal "FamilyWorkflowMigrationWorkflow" executes state hand-off migration to the family namespace
    Then it snapshots the state digest, starts a fresh workflow in the verified family namespace with a business-readable workflow ID, and terminates the "agentops" copy with an explicit hand-off reason
    And if termination is retried after the target workflow already started, recovery finishes terminating "agentops" without starting a duplicate family workflow

  @negative @fail-closed
  Scenario: Router and migrator reject hashes, card numbers, or PR numbers in workflow IDs, unverified namespaces, non-running sources, or unauthorized actors
    Given a workflow ID containing a commit hash, card key, or PR number, an unverified target namespace, a non-running source workflow, or an unauthorized actor
    When routing or state hand-off migration is requested
    Then the operation fails closed with an explicit error code and writes no corrupted migration state

  @idempotency
  Scenario: Re-running state hand-off migration for an already migrated workflow is deterministic and idempotent
    Given a running workflow in "agentops" that has already completed state hand-off migration
    When the same migration request is executed again
    Then it returns "idempotent_replay" true with the original hand-off record and performs zero duplicate starts or terminations
