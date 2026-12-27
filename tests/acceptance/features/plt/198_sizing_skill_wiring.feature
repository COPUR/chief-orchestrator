@UC-PLT-138 @PLT-FS-89 @PLT-F188 @PLT-256
Feature: Provider-agnostic COSMIC and Story Point sizing skill resolution and Gate A estimation wiring
  As the owner operating the platform orchestrator
  I want every card-authoring, sub-agent, and Gate A estimation role to resolve and apply the COSMIC/SP sizing skill regardless of provider
  So that every card carries an auditable ISO 19761 CFP functional-process breakdown and Gate A blocks non-conforming size estimates

  @UC-PLT-138 @PLT-FS-89 @PLT-F188 @p0 @happy-path @role-resolution
  Scenario: Relevant card-authoring, worker, and Gate A roles resolve the sizing skill
    Given the "sizing" policy module is registered with YAML front matter fields "id", "description", "paths", "always_apply", and "roles"
    When "resolve_skill_set(role, repo_paths, provider)" runs for roles "chief", "business-architect", "drafter", "subagent_worker", and "gate_a_checker"
    Then every one of those roles includes "sizing" in its resolved skill IDs

  @UC-PLT-138 @PLT-FS-89 @PLT-F188 @p0 @provider-agnostic
  Scenario: Skill resolution and generated skill artifacts are identical across providers
    Given the "sizing" policy module is registered in the repository
    When "resolve_skill_set(role, repo_paths, provider)" is called for the same role and repository paths with distinct provider values "provider-alpha", "provider-beta", and ""
    Then the returned ordered skill ID lists are identical across all provider values
    And the emitted skill and adapter outputs contain zero hard-coded model or provider names

  @UC-PLT-138 @PLT-FS-89 @PLT-F188 @p0 @generator @content
  Scenario: Deterministic generator emits skills/sizing/SKILL.md with the verbatim COSMIC and Story Point method
    Given the deterministic skill generator is configured with adapters "agents-md", "gemini-md", "claude", "cursor", and "orchestrator-skill"
    When the generator builds outputs from the "sizing" policy module
    Then it deterministically emits "skills/sizing/SKILL.md" containing "COSMIC", "ISO 19761", "Entry (E)", "Exit (X)", "Read (R)", "Write (W)", and "Effort = β0 + (β1 × CFP)"
    And "skills/sizing/SKILL.md" preserves the R² and slope p-value calibration rule, illustrative reference values, card recording rules, Story Points grooming/velocity-only rule, and the Ertaban et al. reference

  @UC-PLT-138 @PLT-FS-89 @PLT-F188 @p0 @card-sizing-wiring
  Scenario: Card-sizing step for chiefs, business-architect, and drafter loads the sizing skill and applies recording rules
    Given an agent running as "chief", "business-architect", or "drafter" enters the card-authoring and card-sizing step
    When the orchestrator assembles the step's active skills and sizing instructions
    Then the step loads "skills/sizing/SKILL.md" and requires CFP with functional-process E/X/R/W counts, a "COSMIC" / "ISO 19761" citation, and separate grooming/velocity-only labelling whenever Story Points are included

  @UC-PLT-138 @PLT-FS-89 @PLT-F188 @p0 @gate-a @negative
  Scenario: Gate A estimation check flags cards missing a COSMIC CFP breakdown, method citation, or Story Point grooming/velocity-only label
    Given a candidate card submitted to Gate A has a bare CFP number without functional-process E/X/R/W counts, omits the "COSMIC" / "ISO 19761" citation, or lists Story Points without CFP or without a grooming/velocity-only label
    When "gate_a_checker" runs the Gate A checklist on the candidate card
    Then Gate A records an estimation finding identifying the missing or non-conforming COSMIC/SP elements
    And all pre-existing Gate A checks execute unchanged without weakening

  @UC-PLT-138 @PLT-FS-89 @PLT-F188 @p0 @gate-a @happy-path
  Scenario: Gate A estimation check passes a card with a conforming COSMIC CFP breakdown and properly labelled Story Points
    Given a candidate card records total CFP with each functional process and its E/X/R/W movement counts, cites "COSMIC" and "ISO 19761", and labels optional Story Points separately as grooming/velocity-only
    When "gate_a_checker" runs the Gate A checklist on the candidate card
    Then the Gate A estimation check passes with zero sizing findings
