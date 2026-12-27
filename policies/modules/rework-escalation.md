---
id: rework-escalation
name: "Rework Escalation by Capability Tier"
description: "Enforce RULE-GOV-04: route sound-input gate failures up to a more capable tier; refine unsound orders before re-dispatch."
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
# RULE-GOV-04: Rework Escalation by Capability Tier (BLOCKER)

- When a pull request fails a merge gate and the input order/spec is sound, the orchestrator MUST route rework up to the next more capable tier (`standard` -> `elevated` -> `expert`), role-based and provider-agnostic, never retrying the same agent at the same tier.
- When the input order/spec is the cause of the failure, the order/spec MUST be re-authored at a refined scope before any re-dispatch.
- Rework round, input soundness verdict, and chosen capability tier MUST be tracked natively in Temporal workflow state and history.
