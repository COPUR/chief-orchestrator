@UC-PLT-81 @PLT-FS-32 @PLT-F126 @RULE-GOV-03 @RULE-SEC-01
Feature: Setup script intake colocation on chief-den and VM config preservation
  As the platform squad
  I want setup-chief-workers.sh to colocate intake on chief-den, preserve profiles.den/profile_by_queue/gate_a,
  and keep vm_dispatch.timeout_s unchanged
  So that regenerating VM config is idempotent and chief-plt never polls disabled Kaneo intake.

  Scenario: Regenerating against a live VM config preserves VM sections and timeout
    Given an existing live VM config with profiles.den, profile_by_queue, and gate_a
    When setup-chief-workers.sh generate-config runs
    Then intake.colocate_on is chief-den, VM sections are preserved verbatim, and timeout_s stays 930

  Scenario: Fresh VM generation produces a valid chief-den config without intake under profiles.live
    Given no existing VM config
    When setup-chief-workers.sh generate-config runs
    Then chief-plt skips intake while chief-den colocates with Kaneo enabled and gate_a has distinct reviewer roles
