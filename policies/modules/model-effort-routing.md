# Model & Effort Routing Policy Module (`RULE-GOV-05`, `BLOCKER`, `DEC-16`)

Cross-reference: `policies/modules/rework-escalation.md` (`EL-170`), `policy/golden-principles/modules/00-core-governance.md`.

## Mandate
Every agent dispatch runs autonomously inside the orchestrator (zero external bot in the loop) and MUST be preceded by a logged, justified routing decision:
- Full model-attribute evaluation: `thinking_mode`, `thinking_budget`, `temperature`, `max_output_tokens`, `context_window`, confidence-shrunk cited benchmark pillars (`s = c*norm + (1-c)*baseline`, `c in {1.0, 0.75, 0.25}`), `estimated_cost_per_step`, `latency_ms`, `rate_limit_remaining`, `tool_use`, `provider_available`.
- Selects the cheapest role-based, provider-agnostic profile clearing `quality_floor = band_floor + role_delta + risk_flag_deltas` maximizing `Q / cost_per_step`.
- Fail closed on missing routing decision, invalid/missing attribute, or Redis outage (no silent fallback to `low`).
- Persists task-lifetime routing state in Redis `routing:<card>`, append-only `agent_economics` metadata (`prompt_sha256`, zero prompt body/PII), Temporal search attributes (`RoutingTier`, `RoutingModel`, `RoutingBand`), and 15m `SKIP` schedule `routing-reconcile`.
- Rework escalation (`EL-170`): +1 tier on 2 failed sound-input rounds, grader hash mismatch, or 2 `REQUEST_CHANGES`; refine scope on unsound-input failures; de-escalate on green.
- Telegram 15m and daily Turkish summaries (`09:00`, `14:00`, `22:00 UTC+4`) report top summary counts and per-run detail lines strictly from Redis `routing:<card>` and `agent_economics` ledger.
