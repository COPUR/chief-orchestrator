@PLT-68 @SEC-DEP @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-68 @UC-PLT-43 @PLT-FS-05 @PLT-F51 @kaneo-backlog
Feature: EV PnC 20-repository dependency and pin hygiene policy engine, templates, and Engineering Lead caller-PR merge gate
  As the platform owner
  I want deterministic dependency and immutable SHA-pin hygiene checks across all 20 EV PnC repositories (dependabot.yml, @sha256 Dockerfiles, Java 25 LTS / Go 1.27 alignment, Gradle lockfile and wrapper distributionSha256Sum, go.sum, and 40-char GitHub Action pins)
  gated behind an explicit Engineering Lead signal before touching caller review.yml/auditor.yml PRs
  So that supply-chain drift across the 20 EV PnC repositories is prevented fail-closed without prematurely modifying caller workflow PRs.

  @happy @pin-hygiene @el-signal-gate
  Scenario: Compliant repository manifest with dependabot.yml, @sha256 Dockerfile, aligned Java 25 LTS / Go 1.27 locks, and 40-char Action SHAs passes validation
    Given the single config loader provides "evpnc_pin_hygiene_env" for all 20 EV PnC repositories with default "caller_pr_el_signal" false, target Java "25", target Go "1.27", and minimum JUnit BOM "5.12.2"
    When "render_dependabot_yml" generates a repository ".github/dependabot.yml" for ecosystems ("github-actions", "gomod", "gradle", "docker") and "evaluate_repo_pin_hygiene" checks a compliant Java or Go repository snapshot
    Then validation passes with zero findings
    And touching caller "review.yml" or "auditor.yml" PRs is held with "CALLER_PR_AWAITS_EL_SIGNAL" while "caller_pr_el_signal" is false, and permitted once "caller_pr_el_signal" is explicitly enabled

  @negative @fail-closed
  Scenario: Missing dependabot.yml, unpinned Dockerfile FROM without @sha256, Java/Dockerfile mismatch, Go < 1.27 or missing go.sum, missing Gradle lockfile or distributionSha256Sum, old JUnit BOM, or tag-pinned Actions fails closed
    Given the EV PnC 20-repository pin hygiene policy is active for "PLT-68"
    When a repository snapshot omits ".github/dependabot.yml", uses an unpinned "FROM eclipse-temurin:25-jre-alpine" without "@sha256:", mismatches Dockerfile JRE major vs Gradle toolchain, uses "go 1.24" or lacks "go.sum" with external requires, omits "gradle.lockfile" or "distributionSha256Sum", uses "junit-bom:5.11.4", pins "actions/checkout@v4" by mutable tag, touches caller workflow PRs before the Engineering Lead signal, or runs under a disabled policy
    Then validation fails closed with explicit violation codes

  @idempotency
  Scenario: Rendering dependabot.yml and evaluating 20-repository pin hygiene is deterministic and side-effect free
    Given identical repository snapshots and ecosystem lists
    When "render_dependabot_yml" and "evaluate_estate_completeness" run repeatedly
    Then every run produces byte-identical YAML and identical 20-repository estate verdicts with zero file mutations

  @documentation @anonymity
  Scenario: Canonical 20-repository SEC-DEP pin hygiene specification passes completeness and strict anonymity checks
    Given the canonical pin hygiene specification "docs/adoption/plt-68-evpnc-dependency-pin-hygiene.md"
    When "validate_pin_hygiene_markdown" checks all 20 EV PnC repositories, all 5 SEC-DEP audit dimensions, workflow ID "/plt/dependency-pin-hygiene/platform-security-resilience/mvp-1/dependabot-and-lock-pins/v01/enforce-dependency-pins", Engineering Lead caller-PR signal rule, and personal-identity hygiene
    Then validation succeeds with zero missing sections and zero personal identity leaks
