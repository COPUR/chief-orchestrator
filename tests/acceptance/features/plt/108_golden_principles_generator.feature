@PLT-171 @UC-PLT-67 @PLT-FS-18 @PLT-F108
Feature: Golden Principles Multi-Adapter Generator
  Scenario: Generator deterministically emits AGENTS.md, GEMINI.md, CLAUDE.md, Cursor rules, and skills
    When golden_principles.generate runs for a Java repository
    Then core and matching domain modules are emitted deterministically with zero hard-coded model names
