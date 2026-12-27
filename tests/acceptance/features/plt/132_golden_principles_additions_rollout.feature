@UC-PLT-87 @PLT-FS-38 @PLT-F132 @PLT-196
Feature: Golden Principles Additions Rollout (RULE-DB-14, RULE-DB-07, RULE-SEC-10, RULE-SEC-11, RULE-K8S-01)
  As the owner operating the platform orchestrator
  I want RULE-DB-14, RULE-DB-07 addendum, RULE-SEC-10, RULE-SEC-11, and RULE-K8S-01 enforced in chief-orchestrator
  So that database roles, TLS/pooling, compliance auditing, tenant header guards, and compose digests meet v4.0 standards

  @p0 @rule-db-14 @rule-sec-11
  Scenario: Applicability ADR and NOSUPERUSER/NOBYPASSRLS role split are recorded
    Given docs/adr/ contains the RULE-DB-14 and RULE-SEC-11 applicability ADR
    When the locked journey test inspects docs/adr/ and DB role setup
    Then FORCE ROW LEVEL SECURITY and NOSUPERUSER/NOBYPASSRLS role separation are enforced

  @p0 @rule-db-07
  Scenario: PostgreSQL TLS verify-full and PgBouncer transaction pooling are configured
    Given deploy/db/pgbouncer.ini configures pool_mode=transaction, max_prepared_statements, and verify-full
    When the locked journey test inspects compose, config, deploy, and runtime source
    Then TLS verify-full and transaction pooling pass with zero session-state SQL commands

  @p0 @rule-sec-10 @rule-sec-11
  Scenario: Unauthorized web access is audited and unsolicited X-Tenant-Id returns 403
    Given src/orchestrator/web.py handles HTTP requests
    When a request arrives with an unsolicited X-Tenant-Id header or unauthorized credentials
    Then web.py rejects unsolicited X-Tenant-Id with 403 and logs AuditAction for unauthorized access

  @p0 @rule-k8s-01
  Scenario: All compose.yml images are pinned by @sha256 digest
    Given compose.yml declares service images
    When the locked journey test inspects every image line
    Then zero unpinned image tags exist
