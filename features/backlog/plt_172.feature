@PLT-172 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-172 @UC-PLT-67 @PLT-FS-18 @PLT-F112 @mvp-2 @ci-pack @kaneo-backlog
Feature: Golden Principles CI Enforcement Pack (ArchUnit, Semgrep, gitleaks, golangci-lint for Go repos)
  As the Orchestrator Maintainer and Platform Owner
  I want a free, local-first CI enforcement pack mapped directly to canonical RULE-IDs in policy/golden-principles/rules-index.yaml (ArchUnit for Java 25 LTS / Spring, Semgrep OSS, gitleaks for RULE-SEC-01, and conditional golangci-lint for Go repos only)
  So that high-risk Golden Principles violations are caught deterministically before Gate B review with zero paid SaaS dependencies.

  @happy @archunit @java-spring
  Scenario: ArchUnit pack catches @Entity leakage and @Transactional misuse while clean Java 25 LTS fixture passes
    Given the single config loader provides "golden_principles_ci_pack_env" targeting Java 25 LTS (never 26 or 27) and workflow "/plt/golden-principles/production-ruleset-v4-governance/mvp-2/golden-principles-ci-pack/v01/run-archunit-rules"
    When the ArchUnit golden-principles pack evaluates a violating Spring controller returning an "@Entity" and annotating a controller method with "@Transactional", a self-invoking "@Transactional" service, and a read query missing "readOnly = true"
    Then findings are emitted as "[BLOCKER][RULE-DB-05]", "[BLOCKER][RULE-DB-01]", and "[CRITICAL][RULE-DB-02]" in normalized "[SEVERITY][RULE-ID] file:line message" format
    And a clean Java 25 LTS Spring fixture passes with zero findings

  @happy @semgrep @gitleaks
  Scenario: Semgrep OSS rules and gitleaks config map to canonical rules-index.yaml IDs and detect secrets and PII log patterns
    Given "policy/golden-principles/ci-pack/semgrep/golden-principles.yaml" and "policy/golden-principles/ci-pack/gitleaks/gitleaks-golden-principles.toml"
    When the Semgrep pack and gitleaks config are validated against "policy/golden-principles/rules-index.yaml" and run against synthetic violating fixtures
    Then every Semgrep rule ID exists in "rules-index.yaml", findings carry canonical IDs (including "RULE-DB-03", "RULE-AUTH-01", "RULE-SEC-01") in "[SEVERITY][RULE-ID] file:line message" format, and gitleaks catches hardcoded secret and PII log patterns with zero real secrets committed

  @happy @go-conditional @idempotency
  Scenario: golangci-lint sqlclosecheck and rowserrcheck config activates only for Go repositories and pack emission is deterministic
    Given one target repository containing "go.mod" and ".go" files and a second target repository with no Go files
    When "emit_ci_pack" runs twice on each target repository and "--check" runs after manual drift
    Then ".golangci.yml" enabling "sqlclosecheck" and "rowserrcheck" ("RULE-DB-07") is emitted only for the Go repository
    And repeated emission is byte-deterministic while any manual edit triggers drift detection failure

  @negative @fail-closed @documentation @anonymity
  Scenario: Invalid Java version, unknown Semgrep RULE-ID, disabled policy, or incomplete adoption dossier fails closed
    Given a configuration specifying Java 26 or 27, a Semgrep rule referencing an unknown RULE-ID absent from "rules-index.yaml", a disabled CI pack policy, or an adoption dossier containing personal identity
    When validation runs
    Then validation fails closed with explicit violation codes and writes zero partial artifacts
