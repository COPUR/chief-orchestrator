@PLT-66 @LOCAL-ENV @DOCKER-REQ @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-66 @kaneo-backlog
Feature: Local host Docker, MCP Toolkit, and tooling inventory contract with mediated [DOCKER-REQ] safety gates
  As the platform owner
  I want the [LOCAL-ENV] local host inventory (containers, Docker MCP Toolkit profiles, resource limits, tool versions) and the Kai-mediated [DOCKER-REQ] request protocol codified and enforced
  So that agents never mutate protected Kaneo/Postgres/Temporal infrastructure, never run prune/privileged/docker.sock/host-mount operations, never leak env/secret values, route destructive operations to DEC owner approval, and keep bounded audit trails.

  @happy @inventory @docker-req
  Scenario: Valid direct [DOCKER-REQ] commands (ps, logs, bounded req-* run, compose up, mcp ls) pass and destructive commands route to DEC Proposed
    Given the single config loader provides "local_env_inventory_env" with max 5 commands per request, default memory limit "512m", and CPU limit "1"
    When an agent submits a "[DOCKER-REQ] inspect test stack" request with up to 5 allowed "CMD:" lines including "run req-smoke alpine:3.20 --mem 512m --cpus 1"
    Then "evaluate_docker_request" approves direct execution with bounded defaults ("512m", "1" CPU) and zero violations
    And when a request includes destructive verbs ("rm req-smoke", "rmi foo:1", "compose demo down", or "mcp remove default kong") without an Accepted DEC card, it routes to "requires_dec_approval" true on the "DEC" board and approves once "product-owner" marks the linked "DEC-<n>" card "Accepted"

  @negative @fail-closed
  Scenario: Protected containers, system/volume prune, privileged or docker.sock mounts, non-req container names, >5 commands, path traversal, or secret leaks fail closed
    Given the "[LOCAL-ENV]" and "[DOCKER-REQ]" policy is active for "PLT-66"
    When a "[DOCKER-REQ]" request targets "agent-squads-kaneo" or "ah-kaneo", invokes "system prune" or "volume rm", passes "--privileged" or "docker.sock" or host bind mounts, uses a "run" container name without "req-", exceeds 5 "CMD:" lines, traverses outside "<stack>/<file>" in "FILE:", or runs under a disabled policy
    Then validation fails closed with explicit violation codes and writes zero entries to the Docker audit ledger

  @idempotency @audit-ledger
  Scenario: Recording identical [DOCKER-REQ] executions in the audit ledger is idempotent and masks secrets
    Given a valid "[DOCKER-REQ]" request was already recorded in "DockerAuditLedger"
    When the identical request is submitted a second time
    Then the audit ledger returns "duplicate" true and "recorded" false without appending a second audit record

  @documentation @anonymity
  Scenario: Canonical [LOCAL-ENV] inventory document covers all 6 sections with zero secret values and zero personal identity leaks
    Given the canonical local environment inventory document "docs/adoption/plt-66-local-env-inventory.md"
    When "validate_local_env_markdown" checks all 6 inventory sections, protected container list, MCP Toolkit profiles, resource read-only rule, "[DOCKER-REQ]" protocol, and anonymity
    Then validation succeeds with zero missing sections and zero personal identity or secret leaks
