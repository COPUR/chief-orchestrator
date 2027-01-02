@UC-PLT-60 @PLT-FS-11 @PLT-F93 @PLT-164
Feature: Scheduled Turkish Telegram Digest (Asia/Dubai 09:00, 14:00, 22:00)
  As the owner
  I want a scheduled Turkish Telegram executive digest firing at 09:00, 14:00, and 22:00 Asia/Dubai (UTC+4) using a low-cost model
  So that I stay informed of all platform activity without secret leaks, duplicate messages, or silent model cost escalation

  @UC-PLT-60 @PLT-FS-11 @PLT-F93 @p0 @schedule
  Scenario: Temporal schedule fires at 09:00, 14:00, and 22:00 Asia/Dubai with SKIP overlap and paused default
    Given Temporal client in namespace "agentops"
    When ensure_telegram_digest_schedule runs with default settings
    Then schedule "telegram-daily-digest" is created on queue "chief-plt" with cron "0 9,14,22 * * *", timezone "Asia/Dubai", overlap SKIP, and paused=true

  @UC-PLT-60 @PLT-FS-11 @PLT-F93 @p0 @masking
  Scenario: Collected activity is masked before LLM summarization, Telegram send, and Kaneo recording
    Given collected work since watermark contains a secret token
    When run_telegram_digest executes
    Then the LLM prompt, Telegram message, and Kaneo record all have the secret masked

  @UC-PLT-60 @PLT-FS-11 @PLT-F93 @p0 @model
  Scenario: Digest uses gemini-3.5-flash-lite with effort low and fails closed on model_unavailable
    Given DIGEST_MODEL is "gemini-3.5-flash-lite" and effort is "low"
    When the model is unavailable
    Then run_telegram_digest fails closed with "model_unavailable" and never escalates to a higher-cost model

  @UC-PLT-60 @PLT-FS-11 @PLT-F93 @p0 @turkish
  Scenario: Active window produces plain Turkish digest with executive summary first
    Given merged PRs, opened PRs, Gate B decisions, chief orders, blockers, and Kaneo changes since watermark
    When run_telegram_digest executes
    Then the Turkish digest starts with "Yönetici Özeti:" and is sent to Telegram and recorded on Kaneo

  @UC-PLT-60 @PLT-FS-11 @PLT-F93 @p0 @quiet
  Scenario: Quiet window produces a concise Turkish no-activity summary
    Given zero activity since the last watermark
    When run_telegram_digest executes
    Then a concise Turkish no-activity summary is delivered and recorded

  @UC-PLT-60 @PLT-FS-11 @PLT-F93 @p0 @splitting
  Scenario: Digest longer than 4096 chars splits cleanly with executive summary in message 1
    Given a generated Turkish digest of 5500 characters
    When split_telegram_message runs
    Then each chunk is <= 4096 characters and chunk 1 starts with the executive summary

  @UC-PLT-60 @PLT-FS-11 @PLT-F93 @p0 @idempotency
  Scenario: Retrying the same schedule slot key does not send duplicate Telegram or Kaneo records
    Given slot "2026-12-25T09:00+04:00" was already delivered
    When run_telegram_digest is retried for the same slot
    Then it returns "idempotent_replay" without sending Telegram or writing Kaneo again

  @UC-PLT-60 @PLT-FS-11 @PLT-F93 @p0 @failure
  Scenario: Telegram delivery failure does not advance watermark or fabricate Kaneo delivered status
    Given telegram_sender raises a network error
    When run_telegram_digest executes
    Then the watermark is NOT advanced and Kaneo is NOT marked delivered

  @UC-PLT-60 @PLT-FS-11 @PLT-F93 @p0 @workflow
  Scenario: TelegramDigestWorkflow executes cleanly in Temporal time-skipping environment
    Given a Temporal time-skipping WorkflowEnvironment
    When TelegramDigestWorkflow runs for a slot
    Then it completes with structured digest status

  @UC-PLT-60 @PLT-FS-11 @PLT-F93 @p0 @portability
  Scenario: Digest module contains zero Mac dependencies
    Given src/orchestrator/telegram_digest.py
    When scanned for Mac-only references
    Then zero limactl, /Users/, or keychain references exist
