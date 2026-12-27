@UC-PLT-140 @PLT-FS-91 @PLT-F190 @PLT-258
Feature: Telegram-to-Colab LLM bridge auto-wake on owner message with durable queue and L4 503 handling
  As the owner using the Telegram LLM bridge
  I want a message sent while the model is off to wake it and be answered later
  So that no prompt fails or is lost when the runtime is off or idle-stopped

  @p0 @happy-path
  Scenario: Plain owner message while the runtime is off wakes the model and is answered
    Given the Colab runtime is off and the daily unit cap is not reached
    When the owner sends a plain chat message that is not a command
    Then the bridge replies immediately "Model uyanıyor, ~X dk" with X the estimated wake-up minutes
    And the prompt is stored in the durable on-VM queue
    And the L4 runtime starts on included units only, loads the GGUF and becomes healthy
    And the queued prompt is run and its answer is sent to the owner

  @p0 @happy-path
  Scenario: /llm while the runtime is off wakes the model instead of failing
    Given the Colab runtime is off
    When the owner sends "/llm <prompt>"
    Then the bridge does not answer "No active LLM session. Send /llm_on first."
    And it replies "Model uyanıyor, ~X dk", queues the prompt durably, wakes the runtime and sends the answer

  @p0 @idle
  Scenario: Message after the 15-minute idle shutdown wakes the model again
    Given the runtime was stopped by the 15-minute idle shutdown
    When the owner sends a plain message or "/llm <prompt>"
    Then the bridge replies "Model uyanıyor, ~X dk", queues the prompt, wakes the runtime and sends the answer
    And the idle shutdown remains 15 minutes after the last served prompt

  @p0 @ordering
  Scenario: Several prompts sent while waking are answered in arrival order with one runtime
    Given a wake-up is in progress
    When the owner sends three more prompts
    Then they are appended to the durable queue and no second runtime is started
    And after /health is OK the prompts are run in arrival order and answers are sent in that order

  @p0 @cap
  Scenario: Daily cap of 6 units refuses the wake-up and keeps the queue
    Given 6 included units have been used today
    When the owner sends a prompt while the runtime is off
    Then the bridge refuses with the daily cap notice and starts no runtime
    And every queued prompt stays in the durable queue

  @p0 @l4-503
  Scenario: L4 503 during auto-wake retries with backoff, then notifies the owner and keeps the queue
    Given the Colab L4 allocation returns 503
    When an owner prompt triggers auto-wake
    Then the bridge retries the allocation with exponential backoff for up to 15 minutes
    And if it is still unavailable after 15 minutes the owner receives one unavailability notice
    And every queued prompt stays in the durable queue

  @p0 @l4-503 @llm-on
  Scenario: /llm_on handles an L4 503 instead of failing silently
    Given the Colab L4 allocation returns 503
    When the owner sends "/llm_on"
    Then the bridge retries with exponential backoff for up to 15 minutes
    And if it is still unavailable the owner receives an unavailability notice
    And the owner always gets a reply, never silence

  @p0 @durability
  Scenario: Queued prompts survive a bridge restart
    Given prompts are queued and the runtime is still waking
    When the bridge process restarts
    Then the queued prompts are reloaded from the durable queue in their original order
    And the wake-up resumes and each answer is sent once

  @p0 @security
  Scenario: Non-owner chat is rejected
    Given a message from a chat that is not the owner chat
    When it is a plain message or "/llm <prompt>"
    Then it is ignored silently, nothing is queued and no runtime is started

  @p0 @security @leak-scan
  Scenario: Leak scan blocks a prompt before it is queued
    Given the runtime is off
    When the owner sends a plain message or "/llm <prompt>" that matches a secret, email or IBAN leak rule
    Then the prompt is blocked locally, the owner is told which leak rule matched without echoing the value
    And the prompt is not queued, not sent off the VM, and no runtime is started

  @p1 @manual
  Scenario: /llm_on stays the manual warm-up
    Given the runtime is off
    When the owner sends "/llm_on"
    Then the runtime starts as today and the owner is told the session is active

  @p1 @optimization
  Scenario: Cached llama.cpp build and GGUF on Google Drive shorten the cold start
    Given the llama.cpp build and the GGUF are cached on Google Drive
    When the runtime wakes
    Then it reuses the cached build and GGUF instead of rebuilding or downloading them
    And the cold-start time before and after caching is measured and recorded
