@UC-PLT-67 @PLT-FS-18 @PLT-F112 @mvp-2 @ci-pack
Feature: CI Enforcement Pack (Free, Local-First)
  As the Orchestrator Maintainer
  I want reusable CI enforcement rules mapped to canonical RULE-IDs
  So that Java/Spring, secret-hygiene, and Go violations are caught deterministically before Gate B

  @UC-PLT-67 @PLT-FS-18 @PLT-F112 @p0 @archunit @java-spring
  Scenario: ArchUnit pack flags @Entity in controller signatures and @Transactional misuse
    Given a sample Java 25 / Spring module containing a controller returning an "@Entity" and a controller method annotated with "@Transactional"
    When the ArchUnit golden-principles suite runs locally
    Then it fails reporting canonical IDs "RULE-DB-05" and "RULE-DB-01"

  @UC-PLT-67 @PLT-FS-18 @PLT-F112 @p0 @semgrep @gitleaks
  Scenario: Semgrep rules and gitleaks detect mapped violations and secrets using free local-first tools
    Given a sample fixture containing a hardcoded secret and a rule pattern mapped in the Semgrep pack
    When Semgrep and gitleaks run locally
    Then findings carry the canonical RULE-IDs (including "RULE-SEC-01") with zero paid SaaS calls

  @UC-PLT-67 @PLT-FS-18 @PLT-F112 @p0 @go-conditional
  Scenario: golangci-lint sqlclosecheck and rowserrcheck config activates only where Go repos exist
    Given one target repo with "go.mod" and one target repo without Go files
    When the CI pack emitter runs
    Then "sqlclosecheck" and "rowserrcheck" config is enabled only for the Go repository
