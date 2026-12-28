---
id: model-effort-routing
name: "Autonomous fail-closed model and effort routing (RULE-GOV-05)"
description: "Autonomous, fail-closed model and effort routing inside the orchestrator using Temporal workflow state, visibility search attributes, and the append-only agent_economics ledger (RULE-GOV-05 / DEC-16)."
paths:
  - "**/*"
always_apply: true
roles:
  - chief
  - business-architect
  - drafter
  - subagent_worker
  - gate_a_checker
  - gate_b_reviewer
---
# Model & Effort Routing Policy (`RULE-GOV-05` / `DEC-16`)

Autonomous, fail-closed model and effort routing inside the orchestrator (no external bot in the loop).

## Normative Rules
- Every agent dispatch MUST be preceded by a logged, justified routing decision from `src/orchestrator/model_routing.py` (`config/routing-table.yaml`).
- Evaluates the full model-attribute set: `thinking_mode`, `thinking_budget`, `temperature`, `max_output_tokens`, `context_window`, cited public benchmark pillars with confidence shrink `c in {1.0, 0.75, 0.25}`, `estimated_cost_per_step`, `latency_ms`, `rate_limit_remaining`, `tool_use`, `provider_available`, `Q`, `floor`, and `rationale`.
- Selects the cheapest provider-agnostic model clearing `quality_floor(band, role, risk_flags)` maximizing `Q / estimated_cost_per_step`.
- Fail closed on missing routing decision, invalid/missing attribute, or Temporal visibility outage (no silent fallback to `low`).
- Persists task-lifetime routing state in Temporal workflow state, memo (carried across child workflows and continue-as-new), visibility search attributes (`RoutingTier`, `RoutingModel`, `RoutingBand`, `RoutingEffort`, `RoutingThinking`), append-only `agent_economics` ledger (`prompt_sha256`, zero prompt body/PII), and 15m `SKIP` schedule `routing-reconcile`.
- Rework escalation (`EL-170`): +1 tier on 2 failed sound-input rounds, grader hash mismatch, or 2 `REQUEST_CHANGES` via workflow signal/update; refine scope on unsound-input failures; de-escalate on green completion.
- Telegram 15m and daily Turkish summaries (`09:00`, `14:00`, `22:00 UTC+4`) report top summary counts and per-run detail lines strictly from Temporal visibility and `agent_economics` ledger.
