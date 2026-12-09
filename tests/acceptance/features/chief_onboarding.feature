@chiefs @live-dispatch
Feature: Chiefs onboard themselves and pull their DEN work
  Chiefs are not a static list. A chief registers itself through the chief gateway with its own token, keeps itself live
  with heartbeats and pulls its dispatched cards with next_work. A card goes only to a registered, healthy chief; when the
  heartbeat lapses the card returns to the queue and an escalation is recorded.

  Scenario: Chief registers, receives a DEN card, heartbeat lapses, card is requeued
    Given the live dispatch worker runs on the acceptance Temporal
    And the DEN chief "den-chief" registers itself through the chief gateway
    When a DEN card "DEN-901" is started for live dispatch
    Then the chief's next_work returns card "DEN-901"
    And the Kaneo card "DEN-901" is assigned to the chief's Kaneo user with the orders comment
    When the heartbeat of "den-chief" lapses
    Then card "DEN-901" is requeued with an escalation recorded
    And card "DEN-901" waits in the queue for a healthy chief
    When "den-chief" heartbeats again
    Then the chief's next_work returns card "DEN-901"
    When the chief completes "DEN-901" with a note and no pull request
    Then card "DEN-901" ends as "reported_no_pr" without a merge

  Scenario: Another chief cannot pull or heartbeat for the DEN chief
    Given the live dispatch worker runs on the acceptance Temporal
    And the DEN chief "den-chief" registers itself through the chief gateway
    When the CON chief tries to heartbeat as "den-chief"
    Then the gateway refuses it as forbidden
    And the refusal is audited
