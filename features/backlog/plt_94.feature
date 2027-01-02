@PLT-94 @UC-PLT-52 @PLT-FS-07 @PLT-F66 @mvp-1 @regression @kaneo-backlog
Feature: EV_PNC_loyalty and EV_PNC_invoicing Testcontainers Kafka and PostgreSQL integration gate
  As the platform application architect
  I want EV_PNC_loyalty and EV_PNC_invoicing to run real Testcontainers Kafka and PostgreSQL integration suites verifying earn/burn idempotency, transactional outbox persistence and relay, and duplicate and out-of-order event handling in free self-hosted CI
  So that broker and database concurrency or ordering bugs fail CI deterministically without in-memory fakes or flaky sleeps

  Scenario: Loyalty and invoicing Testcontainers suites pass CI with real Kafka and PostgreSQL containers
    Given "COPUR/EV_PNC_loyalty" configures Java 25 Testcontainers Kafka and PostgreSQL integration tests for earn/burn idempotency
    And "COPUR/EV_PNC_invoicing" configures Java 25 Testcontainers Kafka and PostgreSQL integration tests for outbox persistence and relay
    When the Testcontainers integration gate evaluates both repositories and their JUnit reports
    Then both repositories pass green on free self-hosted CI with zero skipped or failing container tests

  Scenario: Loyalty earn and burn events handle duplicates and out-of-order arrival idempotently
    Given member "mem-101" receives a burn event for session "sess-9" before its paired earn event
    When the paired earn event arrives and both earn and burn events are replayed as duplicates
    Then the member balance reconciles deterministically once with zero duplicate ledger mutations

  Scenario: Invoicing transactional outbox and relay handle duplicates and out-of-order versions idempotently
    Given invoice "inv-201" persists an atomic invoice and outbox record and receives version 2 before stale version 1
    When the outbox relay publishes to Kafka and duplicate deliveries occur
    Then each outbox event relays idempotently and stale out-of-order version 1 never overwrites version 2

  Scenario: In-memory substitutes, Thread.sleep, missing container tests, or failed JUnit runs fail closed
    Given a repository substitutes H2 for PostgreSQL, uses Thread.sleep, or omits out-of-order container tests
    When the Testcontainers integration gate inspects the repository snapshot
    Then CI validation fails closed with explicit guardrail violations
