@UC-PLT-136 @PLT-FS-87 @PLT-F186 @PLT-261
Feature: Hotfix live Telegram LLM bridge /llm reply import crash and silent controller errors
  As the owner using the Telegram LLM bridge
  I want /llm replies to resolve format_llm_reply_chunks without requiring the orchestrator package and controller errors to send a short masked reply
  So that owner messages never fail silently with ModuleNotFoundError or unguarded Colab CLI RuntimeError

  @p0 @import-smoke
  Scenario: Deployed bridge sends /llm replies without orchestrator package on sys.path
    Given the Telegram bridge runs from its deploy folder with no orchestrator package importable
    When an owner /llm reply is sent through Telegram.send_llm
    Then the reply reaches the owner chat with zero ModuleNotFoundError

  @p0 @cli-errors
  Scenario: Colab CLI RuntimeError in /llm_on or /llm_status sends a masked failure message
    Given the Colab CLI exits non-zero during /llm_on or /llm_status
    When the owner sends /llm_on or /llm_status
    Then the owner receives a masked failure message and the bridge keeps polling

  @p0 @update-guard
  Scenario: Unexpected exception during an owner update sends one masked error and keeps loop alive
    Given an unexpected exception occurs while handling an owner update
    Then the owner receives one short masked error with no path, stack trace, or secret
    And a non-owner chat receives nothing
