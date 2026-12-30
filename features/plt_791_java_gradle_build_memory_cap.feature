@PLT-791 @UC-PLT-791 @PLT-FS-791 @PLT-F-791
Feature: Cap Java and Gradle build memory and serialize heavy builds
  Scenario: Heavy Java builds serialize with capped heap
    Given two Java/Gradle builds trigger simultaneously
    When the build wrapper runs
    Then only one heavy build executes at a time with capped JVM memory
    And no OOM kill occurs

  Scenario: Build lock is released after failure
    Given a heavy build holds the lock
    When the build exits with an error
    Then the lock is released and the next build runs

  Scenario: Waiting build times out
    Given another heavy build holds the lock
    When a new build waits longer than the configured lock timeout
    Then it exits with a distinct nonzero status without starting the build
