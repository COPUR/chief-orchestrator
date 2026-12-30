@PLT-171 @UC-PLT-67 @PLT-FS-18 @PLT-F107
Feature: Golden Principles Single Source of Truth
  Scenario: All 12 sources, SOURCES.sha256, 5 neutral modules, rules-index.yaml, and DECISION-LOG.md exist
    When policy/golden-principles is validated
    Then all 12 sources match SOURCES.sha256 and all 5 modules have valid YAML front matter and DEC-01..DEC-11
