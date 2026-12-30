@PLT-740 @UC-PLT-740 @PLT-FS-740 @PLT-F-740
Feature: Restore Rex named-session agy dispatch with scored Gemini routing
  Scenario: Dispatch inside named Rex session
    Given Rex server is active and a scored Gemini neon/carbon routing decision exists
    When a chief dispatches a card
    Then the agy process runs inside a named Rex session with the routed model and effort
    And the session reference is recorded in workflow metadata

  Scenario: Preserve fail-closed scored routing
    Given a dispatch request lacks a scored routing decision
    When the Rex dispatcher is invoked
    Then dispatch is refused before launching any Rex session
    And no default effort is substituted

  Scenario: Degrade with debt when Rex is inactive
    Given the Rex server is unreachable
    When a chief dispatches a scored order
    Then a non-blocking debt finding is recorded and dispatch falls back cleanly
    And the pipeline does not stall
