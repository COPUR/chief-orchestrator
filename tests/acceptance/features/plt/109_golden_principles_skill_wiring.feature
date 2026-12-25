@PLT-171 @UC-PLT-67 @PLT-FS-18 @PLT-F109
Feature: Golden Principles Provider-Agnostic Skill Wiring
  Scenario: Every agent role resolves golden-core and matching domain skills independent of provider
    When resolve_skill_set runs for chief, business-architect, drafter, gate_a_checker, gate_b_reviewer, and subagent_worker
    Then golden-core is always included and output is identical across providers
