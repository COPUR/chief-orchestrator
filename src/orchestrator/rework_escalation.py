"""Per-dispatch capability tier plumbing, rework-escalation rule (RULE-GOV-04), and native Temporal workflow.

Trace: UC-PLT-141 / PLT-FS-92 / PLT-F191 (PLT-259).
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Mapping

from temporalio import activity, workflow

RULE_ID = "RULE-GOV-04"
TEMPORAL_NAMESPACE = "agentops"

CAPABILITY_TIERS: tuple[str, ...] = ("standard", "elevated", "expert")
TIER_TO_EFFORT: dict[str, str] = {
    "standard": "medium",
    "elevated": "high",
    "expert": "xhigh",
}
ROLE_DEFAULT_TIER: dict[str, str] = {
    "chief": "standard",
    "business-architect": "elevated",
    "drafter": "standard",
    "subagent_worker": "standard",
    "gate_a_checker": "elevated",
    "gate_b_reviewer": "elevated",
}


def extract_enqueue_tier(payload: Mapping[str, Any] | None) -> str | None:
    """Extract optional per-dispatch capability tier from a chief enqueue payload; absent returns None."""
    if not isinstance(payload, Mapping):
        return None
    raw = str(payload.get("capability_tier") or payload.get("tier") or "").strip().lower()
    if not raw:
        return None
    if raw not in CAPABILITY_TIERS:
        raise ValueError(f"unsupported capability tier: {raw!r}")
    return raw


def resolve_dispatch_tier(role: str, *, provider: str = "") -> str:
    """Role-based, provider-agnostic capability tier resolution (zero vendor model names)."""
    _ = provider  # Explicitly provider-agnostic
    return ROLE_DEFAULT_TIER.get(str(role or "").strip().lower(), "standard")


def build_dispatch_invocation_env(
    *,
    base_env: Mapping[str, str] | None,
    tier: str | None,
    effort: str | None = None,
) -> dict[str, str]:
    """Return a per-invocation env dict with tier/effort when provided; never mutates base_env."""
    env = dict(base_env or {})
    if tier is None:
        return env
    norm = str(tier).strip().lower()
    if norm not in CAPABILITY_TIERS:
        raise ValueError(f"unsupported capability tier: {tier!r}")
    env["CHIEF_CAPABILITY_TIER"] = norm
    env["CHIEF_EFFORT"] = str(effort or TIER_TO_EFFORT[norm])
    return env


def next_capability_tier(current_tier: str) -> str:
    """Return the next more capable tier on the ladder (capped at top tier 'expert')."""
    norm = str(current_tier or "standard").strip().lower()
    if norm not in CAPABILITY_TIERS:
        return "elevated"
    idx = CAPABILITY_TIERS.index(norm)
    return CAPABILITY_TIERS[min(idx + 1, len(CAPABILITY_TIERS) - 1)]


def evaluate_rework_decision(
    *,
    gate_failed: bool,
    input_sound: bool,
    current_tier: str = "standard",
) -> dict[str, Any]:
    """Evaluate rework-escalation rule: sound-input gate fail -> route_up; unsound input -> refine_order."""
    norm = str(current_tier or "standard").strip().lower()
    if not gate_failed:
        return {"branch": "none", "next_tier": norm, "reason": "gate_passed"}
    if not input_sound:
        return {"branch": "refine_order", "next_tier": norm, "reason": "unsound_input_requires_refinement"}
    nxt = next_capability_tier(norm)
    return {"branch": "route_up", "next_tier": nxt, "reason": "sound_input_gate_failure_route_up"}


def enforce_rework_escalation_rule(
    *,
    gate_failed: bool,
    input_sound: bool,
    previous_tier: str,
    next_tier: str,
) -> dict[str, Any]:
    """Enforce RULE-GOV-04 at Gate A / Gate B / CI: sound-input gate failure must route up tier."""
    if not gate_failed or not input_sound:
        return {"ok": True, "rule_id": RULE_ID, "severity": "NONE", "reason": "not_applicable"}
    prev_n = str(previous_tier or "standard").strip().lower()
    next_n = str(next_tier or "standard").strip().lower()
    expected = next_capability_tier(prev_n)
    prev_idx = CAPABILITY_TIERS.index(prev_n) if prev_n in CAPABILITY_TIERS else 0
    next_idx = CAPABILITY_TIERS.index(next_n) if next_n in CAPABILITY_TIERS else 0
    if prev_n != CAPABILITY_TIERS[-1] and next_idx <= prev_idx:
        return {
            "ok": False,
            "rule_id": RULE_ID,
            "severity": "BLOCKER",
            "reason": f"sound-input gate failure retried at tier '{next_n}' instead of routing up to '{expected}'",
        }
    return {"ok": True, "rule_id": RULE_ID, "severity": "NONE", "reason": "escalated"}


@activity.defn(name="rework_escalation_route_up")
async def run_route_up_activity(payload: dict[str, Any]) -> dict[str, Any]:
    return {"branch": "route_up", "card_key": payload.get("card_key", ""), "tier": payload.get("next_tier", "elevated")}


@activity.defn(name="rework_escalation_refine_order")
async def run_refine_order_activity(payload: dict[str, Any]) -> dict[str, Any]:
    return {"branch": "refine_order", "card_key": payload.get("card_key", ""), "tier": payload.get("next_tier", "standard")}


@workflow.defn(name="ReworkEscalationWorkflow")
class ReworkEscalationWorkflow:
    """Native Temporal workflow tracking rework_round, input_soundness, capability_tier, and idempotent signals."""

    def __init__(self) -> None:
        self._card_key: str = ""
        self._rework_round: int = 0
        self._input_soundness: str = "unknown"
        self._capability_tier: str = "standard"
        self._history: list[dict[str, Any]] = []
        self._seen_attempts: set[str] = set()
        self._pending: list[dict[str, Any]] = []
        self._done: bool = False

    @workflow.signal
    def record_rework(self, payload: dict[str, Any]) -> None:
        attempt_key = str(payload.get("attempt_key") or "").strip()
        if attempt_key and attempt_key in self._seen_attempts:
            return
        if attempt_key:
            self._seen_attempts.add(attempt_key)
        self._pending.append(dict(payload))

    @workflow.signal
    def complete(self) -> None:
        self._done = True

    @workflow.query
    def state(self) -> dict[str, Any]:
        return {
            "card_key": self._card_key,
            "rework_round": self._rework_round,
            "input_soundness": self._input_soundness,
            "capability_tier": self._capability_tier,
            "history": list(self._history),
        }

    @workflow.run
    async def run(self, cfg: dict[str, Any]) -> dict[str, Any]:
        self._card_key = str(cfg.get("card_key") or "")
        self._capability_tier = str(cfg.get("initial_tier") or "standard")

        while not self._done or self._pending:
            await workflow.wait_condition(lambda: bool(self._pending) or self._done)
            while self._pending:
                ev = self._pending.pop(0)
                gate_failed = bool(ev.get("gate_failed", True))
                input_sound = bool(ev.get("input_sound", True))
                decision = evaluate_rework_decision(
                    gate_failed=gate_failed,
                    input_sound=input_sound,
                    current_tier=self._capability_tier,
                )
                self._rework_round += 1
                self._input_soundness = "sound" if input_sound else "unsound"
                self._capability_tier = str(decision["next_tier"])
                act_payload = {"card_key": self._card_key, "next_tier": self._capability_tier, "round": self._rework_round}
                if decision["branch"] == "route_up":
                    res = await workflow.execute_activity(
                        run_route_up_activity,
                        act_payload,
                        start_to_close_timeout=timedelta(seconds=30),
                    )
                else:
                    res = await workflow.execute_activity(
                        run_refine_order_activity,
                        act_payload,
                        start_to_close_timeout=timedelta(seconds=30),
                    )
                self._history.append({"round": self._rework_round, "branch": decision["branch"], "tier": self._capability_tier, "result": res})
        return self.state()
