"""PLT-750 (UC-PLT-750): GitHub claimed-item hand-off pipeline (mapping, Gate A SoD, enqueue) and coverage ratchet."""
from __future__ import annotations

import hashlib
import re
from typing import Any, Callable, Mapping

TEMPORAL_NAMESPACE = "agentops"
STANDARD_COVERAGE_FLOOR = 85.0
DRAFTER_ROLE = "business-architect"
REQUIRED_MAPPING_FIELDS: tuple[str, ...] = (
    "UseCaseId",
    "FeatureSetId",
    "FeatureId",
    "Gherkin",
    "WorkflowIdPattern",
)
_LITERAL_MODEL_RE = re.compile(r"\b(?:gemini-[0-9a-z.\-]+|gpt-[0-9]|claude-[0-9]|o[13]-)\b", re.I)


def validate_use_case_mapping(body: str) -> list[str]:
    """Return list of missing required use-case mapping fields."""
    text = body or ""
    missing: list[str] = []
    for field in REQUIRED_MAPPING_FIELDS:
        if not re.search(rf"(?im)^\s*(?:-\s*)?{re.escape(field)}\s*:\s*\S+", text):
            missing.append(field)
    return missing


class GitHubHandoffPipeline:
    """Routes claimed GitHub items through mapping check, role-based draft, distinct-role Gate A, and chief enqueue."""

    def __init__(
        self,
        *,
        drafter: Callable[[str, dict[str, Any], str], str],
        gate_a_approver: Callable[[str, str, str], dict[str, Any]],
        enqueue_fn: Callable[[str, str, dict[str, Any]], Any],
    ) -> None:
        self._drafter = drafter
        self._gate_a_approver = gate_a_approver
        self._enqueue_fn = enqueue_fn
        self._enqueued_keys: set[tuple[str, str]] = set()

    def process_claimed_item(self, item: Mapping[str, Any], cfg: Mapping[str, Any]) -> dict[str, Any]:
        card_key = str(item.get("card_key") or item.get("id") or "").strip().upper()
        body = str(item.get("body") or "")
        missing = validate_use_case_mapping(body)
        if missing:
            return {"ok": False, "code": "missing_use_case_mapping", "card_key": card_key, "missing": missing}

        draft = str(self._drafter(card_key, dict(item), DRAFTER_ROLE) or "")
        if _LITERAL_MODEL_RE.search(draft):
            return {"ok": False, "code": "literal_model_in_draft", "card_key": card_key}

        draft_sha = hashlib.sha256(draft.encode("utf-8")).hexdigest()[:16]
        gate_a = dict(self._gate_a_approver(DRAFTER_ROLE, card_key, draft_sha) or {})
        reviewer_role = str(gate_a.get("reviewer_role") or "").strip().lower()
        if not reviewer_role or reviewer_role == DRAFTER_ROLE:
            return {"ok": False, "code": "sod_violation", "card_key": card_key, "reviewer_role": reviewer_role}
        if not bool(gate_a.get("approved")):
            return {"ok": False, "code": "gate_a_rejected", "card_key": card_key, "reason": gate_a.get("reason", "")}

        chief = str(cfg.get("chief") or "PLT").strip().lower()
        queue = f"chief-{chief}"
        idem_key = (card_key, str(item.get("content_sha256") or draft_sha))
        if idem_key in self._enqueued_keys:
            return {"ok": True, "card_key": card_key, "queue": queue, "idempotent_replay": True}

        self._enqueue_fn(
            queue,
            TEMPORAL_NAMESPACE,
            {
                "card_key": card_key,
                "repo": str(cfg.get("repo") or ""),
                "draft_sha": draft_sha,
                "gate_a_reviewer_role": reviewer_role,
            },
        )
        self._enqueued_keys.add(idem_key)
        return {"ok": True, "card_key": card_key, "queue": queue, "draft_sha": draft_sha, "idempotent_replay": False}


def evaluate_coverage_with_ratchet(
    *,
    card_key: str,
    bundle_pct: float,
    module_pcts: Mapping[str, float],
    added_exclusions: int = 0,
    ratchet: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate per-repo coverage against standard 85% floor or an active time-boxed baseline ratchet."""
    blocking: list[str] = []
    if int(added_exclusions) > 0:
        blocking.append("coverage_exclusions_added")

    active = bool(ratchet and ratchet.get("active"))
    terminal = str((ratchet or {}).get("terminal_card") or "").strip().upper()
    is_terminal = active and terminal and str(card_key).strip().upper() == terminal
    floor = STANDARD_COVERAGE_FLOOR if (not active or is_terminal) else float(ratchet.get("floor_pct", STANDARD_COVERAGE_FLOOR))

    if float(bundle_pct) < floor:
        blocking.append("bundle_coverage_below_floor")
    for mod, pct in (module_pcts or {}).items():
        if float(pct) < floor:
            blocking.append(f"module_coverage_below_floor:{mod}")

    return {"ok": len(blocking) == 0, "floor_pct": floor, "blocking": blocking}


def retire_ratchet_on_terminal_merge(
    store: Any,
    *,
    slug: str,
    card_key: str,
    ratchet: Mapping[str, Any],
    actor: str = "gate-b",
) -> dict[str, Any] | None:
    """Disable an active coverage ratchet in config_store when its terminal card merges."""
    cur = store.get(slug)
    if cur is None:
        return None
    retired = {**dict(ratchet), "active": False, "retired_by_card": card_key}
    updated = {**cur, "coverage_ratchet": retired}
    return store.upsert(slug, updated, actor=actor, expected_version=cur.get("version"))
