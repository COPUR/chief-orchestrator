@PLT-132 @FS-ISAC-6 @UC-PLT-BACKLOG @PLT-FS-BACKLOG @PLT-F-132 @UC-PLT-08 @PLT-FS-05 @PLT-F10 @kaneo-backlog
Feature: End-of-life tracking for runtimes, frameworks and components (FS-ISAC #6)
  As the platform and security owner
  I want runtimes, frameworks and components in the software inventory checked against published end-of-life dates with warning-window flagging and idempotent Kaneo card creation
  So that every component past EOL or approaching EOL within the warning window is remediated on time and KPI components_with_known_eol_date_pct >= 100 is sustained.

  @happy @eol @kaneo @kpi
  Scenario: A component that reaches end-of-life or enters the warning window is flagged and opens a Kaneo card
    Given the inventory lists the runtimes, frameworks and components in use with their versions
    And the single config loader provides "eol_tracking_env" for "PLT-132" with a 90-day warning window, KPI threshold 100.0, and workflow pattern "/plt/eol-tracking/platform-security-resilience/mvp-1/eol-tracker/v01/evaluate-component-eol"
    When the EOL check runs against published end-of-life dates
    Then every component that is past EOL or within the warning window is flagged with its EOL date
    And a Kaneo card is opened for each flagged component
    And every inventoried component resolves to a published EOL date achieving KPI "components_with_known_eol_date_pct == 100.0" (>= 100)

  @negative @fail-closed
  Scenario: Unknown EOL coverage, malformed inventory or catalog inputs, disabled policy, unconfigured Kaneo target, or tampered audit chain fails closed
    Given an "EolTracker" enforcing published EOL date coverage, warning-window bounds, and hash-chained audit logging
    When a component has an unknown EOL date (components_with_known_eol_date_pct < 100), blank product or version, invalid category, malformed EOL catalog JSON, disabled policy, unconfigured Kaneo project, or tampered audit ledger
    Then the operation fails closed with explicit violation codes, blocks KPI compliance when any component lacks a known EOL date, and opens zero partial Kaneo cards

  @idempotency @manifest-extractors
  Scenario: Re-running the EOL check and extracting inventory from repository manifests does not duplicate Kaneo cards
    Given components extracted from Dockerfile, go.mod, Gradle, Python, and package.json manifests have already been checked against published EOL dates and flagged into Kaneo cards
    When the same EOL check runs a second time against the same inventory and published EOL catalog
    Then the flagged component statuses, EOL dates, and KPI metrics remain unchanged and zero duplicate Kaneo cards are created

  @documentation @anonymity
  Scenario: Canonical PLT-132 FS-ISAC #6 end-of-life tracking dossier passes completeness and strict anonymity checks
    Given the canonical dossier "docs/adoption/plt-132-fs-isac-6-eol-tracking.md"
    When "validate_eol_tracking_markdown" checks FS-ISAC #6 traceability, EOL catalog matching, warning-window flagging, Kaneo card creation, KPI components_with_known_eol_date_pct >= 100, workflow ID, and personal-identity hygiene
    Then validation succeeds with zero missing sections and zero personal identity leaks
