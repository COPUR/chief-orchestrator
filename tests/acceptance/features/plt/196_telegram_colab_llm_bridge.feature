@UC-PLT-136 @PLT-FS-87 @PLT-F186 @PLT-253
Feature: On-demand Colab LLM access from Telegram with cost, leak-scan and teardown guards
  As the owner operating the platform from Telegram
  I want on-demand L4 LLM sessions started, queried, monitored, and torn down through the existing Telegram bridge
  So that I can consult the model privately within strict daily Pro+ compute limits without leaking secrets or leaving orphaned GPU runtimes

  @UC-PLT-136 @PLT-FS-87 @PLT-F186 @p0 @happy-path
  Scenario: Owner starts an L4 session and receives an advisory reply with reasoning hidden by default
    Given the Telegram bridge serves only owner chat_id "100000001" with 1.2 of 6.0 daily included Pro+ Colab units used and "/think" off
    When the owner sends "/llm_on" followed by "/llm Explain token-bucket rate limiting"
    Then the "agentops" session workflow provisions an L4 runtime via Colab CLI included Pro+ units and starts "llama-server" for "huihui-ai/DeepSeek-R1-Distill-Qwen-32B-abliterated" ("Q4_K_M" GGUF) behind a random auth header
    And the advisory reply streams to chat_id "100000001" with "<think>" blocks omitted, zero commands executed, and zero raw prompt or reply text written to logs, workflow history, or Kaneo

  @UC-PLT-136 @PLT-FS-87 @PLT-F186 @p0 @security @negative
  Scenario: Non-owner Telegram messages are rejected silently without side effects
    Given the Telegram bridge serves only owner chat_id "100000001"
    When unrecognised chat_id "999999999" sends "/llm_on", "/llm Summarise logs", or "/llm_status"
    Then the bridge sends zero Telegram replies to chat_id "999999999" and chat_id "100000001"
    And zero Temporal workflows or Colab CLI subcommands are invoked

  @UC-PLT-136 @PLT-FS-87 @PLT-F186 @p0 @security @privacy @negative
  Scenario: Pre-egress VM leak scan blocks prompts containing keys, emails, or IBANs before leaving the VM
    Given an active L4 LLM session is running for owner chat_id "100000001"
    When the owner sends a "/llm" prompt containing an API secret assignment, an email address, or an IBAN
    Then the VM leak scanner blocks the prompt locally and sends a short refusal notice without echoing the matched value
    And zero requests leave the VM to the Colab runtime and zero raw prompt text is recorded in logs, state files, or Kaneo

  @UC-PLT-136 @PLT-FS-87 @PLT-F186 @p0 @streaming @redaction
  Scenario: Streaming replies over 4096 characters split cleanly while keeping code blocks and redacting secrets
    Given an active L4 LLM session is running for owner chat_id "100000001" with "/think" off
    When "/llm" streams a 9,000-character answer containing a fenced Python code block and an embedded token secret
    Then the dedicated LLM sender delivers 3 ordered Telegram messages each at most 4,096 characters with the fenced code block intact and the secret replaced by "[redacted]"
    And operational "/status" messages still truncate at 600 characters with code blocks omitted

  @UC-PLT-136 @PLT-FS-87 @PLT-F186 @p0 @reasoning
  Scenario: Toggling /think controls whether <think> reasoning blocks appear in /llm replies
    Given an active L4 LLM session is running for owner chat_id "100000001" with "/think" off by default
    When the owner sends "/think" to enable reasoning and asks "/llm Compare quorum intersection in Raft and Paxos"
    Then the bridge confirms "/think" is on and includes the model's "<think>" reasoning block in the reply until "/think" is toggled off again

  @UC-PLT-136 @PLT-FS-87 @PLT-F186 @p0 @cost-guard @idle-timeout
  Scenario: Active Colab runtime shuts down automatically after 15 minutes of inactivity
    Given an active L4 LLM session for owner chat_id "100000001" has received no "/llm" prompt for 15 minutes
    When the 15-minute idle timer fires in the "agentops" Temporal session workflow
    Then the workflow runs Colab CLI "stop", verifies via "sessions" that zero active runtime remains, and notifies the owner of idle shutdown

  @UC-PLT-136 @PLT-FS-87 @PLT-F186 @p0 @cost-guard @daily-cap @negative
  Scenario: Hard daily cap of 6 included Pro+ Colab units blocks new sessions and stops active sessions at the limit
    Given Colab CLI "usage" reports 6.0 Colab compute units consumed today or zero remaining included Pro+ units
    When the owner sends "/llm_on"
    Then the bridge refuses to allocate a runtime, spends zero pay-as-you-go or extra units, and notifies the owner that the 6.0-unit daily cap is reached

  @UC-PLT-136 @PLT-FS-87 @PLT-F186 @p0 @resilience @teardown
  Scenario: Startup or runtime failure triggers shell-trap and workflow teardown leaving zero orphaned runtimes
    Given owner chat_id "100000001" sends "/llm_on" and Colab CLI allocates a new L4 runtime
    When "llama-server" startup or tunnel health verification fails
    Then the remote shell exit trap and Temporal compensation activity execute Colab CLI "stop" and confirm via "sessions" that the runtime is deleted
    And the owner receives a short redacted failure notice

  @UC-PLT-136 @PLT-FS-87 @PLT-F186 @p0 @observability @lifecycle
  Scenario: /llm_status reports today's unit consumption and session state before /llm_off tears the session down
    Given an active L4 LLM session for owner chat_id "100000001" has used 2.4 of 6.0 daily Colab compute units with "/think" off
    When the owner sends "/llm_status" and then sends "/llm_off"
    Then "/llm_status" reports an active session, "/think" off, and 2.4 of 6.0 daily units used, and "/llm_off" stops the Colab runtime and confirms teardown
