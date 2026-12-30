# Feature-Adoption Record: Temporal SDK in Telegram Bridge (PLT-253)

- **Dependency:** `temporalio==1.37.0` (already pinned in `requirements.txt` and inherited by `requirements-dev.txt` via `-r requirements.txt`; no version bump).
- **Adoption decision:** **Adopted** for `deploy/vm/telegram_bridge/telegram_bridge.py` (`_connect_temporal_client` -> `TemporalColabLLMBridge` -> `ColabLLMSessionWorkflow` on namespace `agentops`, task queue `chief-plt`). Uses deterministic `workflow.wait_condition(..., timeout=timedelta(seconds=900))` for 15-minute idle teardown and `try ... finally` compensation activities.
