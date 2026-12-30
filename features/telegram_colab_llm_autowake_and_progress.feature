@PLT-741 @UC-PLT-741 @PLT-FS-741 @PLT-F-741
Feature: Telegram-to-Colab LLM bridge auto-wake, durable FIFO queue, and progress notifications
  Scenario: Auto-wake on owner message when runtime is off
    Given the Colab L4 runtime is stopped and daily usage is under 6 units
    When the owner sends a plain message or /llm command
    Then the bridge persists the prompt to the durable 0600 FIFO queue and sends a wake ETA
    And the runtime starts, emits progress updates, and answers queued prompts in order

  Scenario: Handle L4 503 exhaustion without losing queue
    Given Colab returns 503 for 15 minutes during wake
    When the backoff window expires
    Then the bridge notifies the owner and preserves all queued prompts on disk
    And no prompt is dropped

  Scenario: Enforce daily compute cap and pre-egress leak scan
    Given daily compute usage reaches 6 units or a prompt fails pre-egress leak scan
    When the owner submits a prompt
    Then the bridge refuses execution and retains valid queued items without leaking sensitive data
    And only the owner chat_id is accepted
