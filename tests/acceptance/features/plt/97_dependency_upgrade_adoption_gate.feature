@UC-PLT-64 @PLT-FS-15 @PLT-F97 @PLT-168
Feature: Dependency Upgrade Feature-Adoption Gate Across All 8 Governed Repositories
  As the Platform Chief Orchestrator
  I want every PR that changes a dependency version across all 8 governed repositories to provide release-notes diff analysis against actual repo usage and either mapped adoption cards or a justified no-adoption record
  So that dependency upgrades never land without evaluating breaking changes, deprecations, and new features

  @UC-PLT-64 @PLT-FS-15 @PLT-F97 @p0 @detector
  Scenario: Detects dependency version changes across Maven, Gradle, npm, pip, Dockerfile, and GitHub Actions
    Given PR diff fixtures for Maven, Gradle, npm, pip, Dockerfile, and GitHub Actions
    When detect_dependency_changes runs
    Then each ecosystem dependency version change is extracted accurately

  @UC-PLT-64 @PLT-FS-15 @PLT-F97 @p0 @detector
  Scenario: Returns NOT_APPLICABLE when a PR has no dependency version changes
    Given a PR diff touching only application source files
    When validate_adoption_evidence runs
    Then status is "NOT_APPLICABLE" and gate passes

  @UC-PLT-64 @PLT-FS-15 @PLT-F97 @p0 @opf-ref
  Scenario: Detects OPF PR #87 reference fixture (Spring Boot 4.1.3 -> 4.2.1 across 5 pom.xml files)
    Given the OPF PR #87 reference diff across 5 pom.xml files
    When detect_dependency_changes runs
    Then all 5 pom.xml upgrades from 4.1.3 to 4.2.1 are detected

  @UC-PLT-64 @PLT-FS-15 @PLT-F97 @p0 @validator
  Scenario: Passes GREEN when release-notes diff, repo usage file paths, mapped adoption cards, and publications are complete
    Given a dependency upgrade with complete release-notes diff, repo file-path usage, mapped follow-up Kaneo card, and PR+Kaneo publication
    When validate_adoption_evidence runs
    Then status is "GREEN"

  @UC-PLT-64 @PLT-FS-15 @PLT-F97 @p0 @validator
  Scenario: Passes GREEN with a justified no-adoption record when no new features apply
    Given a dependency upgrade with complete release-notes diff, repo file-path usage, justified no_adoption_reason, and PR+Kaneo publication
    When validate_adoption_evidence runs
    Then status is "GREEN"

  @UC-PLT-64 @PLT-FS-15 @PLT-F97 @p0 @validator @negative
  Scenario: Fails closed RED when release-notes diff or usage file path is missing
    Given a dependency upgrade missing deprecations or file_path usage evidence
    When validate_adoption_evidence runs
    Then status is "RED" with missing-evidence violations

  @UC-PLT-64 @PLT-FS-15 @PLT-F97 @p0 @validator @negative
  Scenario: Fails closed RED when follow-up adoption card lacks UseCaseId/FeatureSetId/FeatureId/Gherkin mapping
    Given a dependency upgrade with an unmapped follow-up Kaneo card and no no_adoption_reason
    When validate_adoption_evidence runs
    Then status is "RED" with unmapped-adoption-card violation

  @UC-PLT-64 @PLT-FS-15 @PLT-F97 @p0 @workflow
  Scenario: DependencyAdoptionGateWorkflow runs in Temporal time-skipping environment
    Given a Temporal time-skipping WorkflowEnvironment on queue "chief-plt"
    When DependencyAdoptionGateWorkflow runs for a governed repo PR
    Then it returns structured gate status

  @UC-PLT-64 @PLT-FS-15 @PLT-F97 @p0 @integration
  Scenario: Gate B and Daily PR integrations block RED dependency adoption gate and route to owning chief
    Given a PR in "COPUR/OPF_Agentive_Platform_V4" with RED dependency adoption gate
    When evaluate_dependency_adoption_gate runs
    Then merge is blocked and a remediation order is routed to "chief-opf"

  @UC-PLT-64 @PLT-FS-15 @PLT-F97 @p0 @idempotency
  Scenario: Idempotent store prevents duplicate PR comments and Kaneo posts for the same (repo, pr, head_sha)
    Given a gate decision already recorded for (repo, pr_number, head_sha)
    When evaluate_dependency_adoption_gate is retried
    Then it returns "idempotent_replay" without duplicate notifications

  @UC-PLT-64 @PLT-FS-15 @PLT-F97 @p0 @repos
  Scenario: All 8 governed repositories are registered
    Given GOVERNED_REPOS
    When checked
    Then den, con, opf, msf, lend, cbdc, plt, and chief-orchestrator are all present

  @UC-PLT-64 @PLT-FS-15 @PLT-F97 @p0 @portability
  Scenario: Dependency adoption gate module masks secrets and has zero Mac dependencies
    Given src/orchestrator/dependency_adoption_gate.py
    When scanned for Mac-only references
    Then zero limactl, /Users/, or keychain references exist
