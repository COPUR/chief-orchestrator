@UC-BDAT-01 @BDAT-FS-01 @BDAT-F01
Feature: Cross-domain banking business architecture
  As the BDAT-BA business architect
  I want verified and traceable architecture documentation in COPUR/fintechbankx-governance-architecture-enablement-enterprise-architecture
  So that architecture decisions support the owner's never-idle architectural backlog

  Scenario: Each banking business capability is linked to its supporting services and owning domain
    Given the architecture documents referenced by docs/README.md exist
    When the architect completes bdat_ba_capability_service_traceability
    Then Each banking business capability is linked to its supporting services and owning domain

  Scenario: A banking capability without a supporting service or owner is reported as a traceability gap
    Given an architecture document has incomplete evidence
    When the architect completes bdat_ba_capability_service_traceability
    Then A banking capability without a supporting service or owner is reported as a traceability gap

  Scenario: Each business entity has one authoritative data owner and documented consuming domains
    Given the architecture documents referenced by docs/README.md exist
    When the architect completes bdat_ba_business_data_ownership
    Then Each business entity has one authoritative data owner and documented consuming domains

  Scenario: Conflicting or missing data ownership is reported with the affected business entity
    Given an architecture document has incomplete evidence
    When the architect completes bdat_ba_business_data_ownership
    Then Conflicting or missing data ownership is reported with the affected business entity

  Scenario: Critical banking services document business continuity requirements and dependencies
    Given the architecture documents referenced by docs/README.md exist
    When the architect completes bdat_ba_service_continuity_catalog
    Then Critical banking services document business continuity requirements and dependencies

  Scenario: A critical banking service without continuity requirements is reported as an architecture gap
    Given an architecture document has incomplete evidence
    When the architect completes bdat_ba_service_continuity_catalog
    Then A critical banking service without continuity requirements is reported as an architecture gap

