@PLT-169 @UC-PLT-65 @PLT-FS-16 @PLT-F100
Feature: Dependency-Ordered Drafting
  As the intake drafter
  I want cards drafted strictly in topological dependency order
  So that blocked cards wait for their prerequisites and dependency cycles are rejected.

  Scenario: Draft cards in topological order when dependencies are done
    Given cards A, B depending on A, and C depending on B with A done
    When dependency ordering runs
    Then B is scheduled before C

  Scenario: Defer blocked cards with explicit blocking keys
    Given card D depends on undone card E
    When dependency ordering runs
    Then D is deferred with blocking_keys containing E

  Scenario: Detect dependency cycles
    Given card X depends on Y and Y depends on X
    When dependency ordering runs
    Then a dependency cycle error is raised with the cycle keys

  Scenario: Mixed ready and blocked queue separates ready cards from deferred cards
    Given ready card R1 and blocked card B1 depending on undone U1
    When dependency ordering runs
    Then R1 is in ready_order and B1 is in deferred with U1
