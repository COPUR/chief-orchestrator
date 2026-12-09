@intake @chat
Feature: Chat intake in the web GUI
  A signed-in release manager describes the work; the assistant asks until the draft has a title, family, Gherkin
  acceptance and KPIs, and submits only on an explicit confirm.

  Scenario: The assistant asks for what is missing and submits on confirm
    Given the intake worker runs on the acceptance Temporal
    And release manager "rm" is signed in to the web GUI
    When "rm" says:
      """
      title: Invoice CSV export
      family: DEN
      KPI: coverage >= 85
      """
    Then the assistant asks for "acceptance"
    When "rm" says the standard Gherkin acceptance
    Then the draft is complete
    When "rm" confirms the draft
    Then the chat work item reaches "handed_off"

  Scenario: Nothing is submitted without an explicit confirm, and a viewer cannot chat
    Given the intake worker runs on the acceptance Temporal
    And release manager "rm" is signed in to the web GUI
    When "rm" says the standard Gherkin acceptance
    And "rm" submits the draft without confirming
    Then the submission is refused with status 400
    And no chat work item exists
    Given viewer "vic" is signed in to the web GUI
    When "vic" says the standard Gherkin acceptance
    Then the submission is refused with status 403
