"""GitHub claimed-item hand-off pipeline (mapping, role-based draft, Gate A SoD, chief enqueue) and coverage ratchet.

Trace: UC-PLT-134 / PLT-FS-85 / PLT-F184 (PLT-251).
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Callable, Mapping

TEMPORAL_NAMESPACE = "agentops"
STANDARD_COVERAGE_FLOOR = 85.0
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
        card_key = str(item.get("card_key") or "")
        body = str(item.get("body") or "")
        repo = str(cfg.get("repo") or "")
        queue = str(cfg.get("queue") or "").strip() or str(cfg.get("chief") or "plt").lower()
        drafter_role = str(cfg.get("drafter_role_profile") or "drafter_standard")
        gate_a_role = str(cfg.get("gate_a_role_profile") or "reviewer_gate_a")

        missing = validate_use_case_mapping(body)
        if missing:
            return {"status": "blocked_mapping_gap", "card_key": card_key, "missing_fields": missing}

        if drafter_role == gate_a_role:
            return {"status": "self_approval_refused", "card_key": card_key}

        order_text = self._drafter(drafter_role, dict(item), repo)
        if not order_text or len(order_text) > 1500 or _LITERAL_MODEL_RE.search(order_text):
            return {"status": "invalid_order_draft", "card_key": card_key}

        order_sha = hashlib.sha256(order_text.encode("utf-8")).hexdigest()
        approval = self._gate_a_approver(gate_a_role, card_key, order_sha)
        if not approval.get("approved"):
            return {"status": "gate_a_rejected", "card_key": card_key}
        if str(approval.get("role") or "") == drafter_role:
            return {"status": "self_approval_refused", "card_key": card_key}
        if str(approval.get("order_sha256") or "") != order_sha:
            return {"status": "approval_sha_mismatch", "card_key": card_key}

        dedupe_key = (card_key, order_sha)
        if dedupe_key in self._enqueued_keys:
            return {"status": "already_enqueued", "card_key": card_key, "order_sha256": order_sha}

        self._enqueued_keys.add(dedupe_key)
        self._enqueue_fn(
            queue,
            TEMPORAL_NAMESPACE,
            {"card_key": card_key, "repo": repo, "order_sha256": order_sha, "order_text": order_text},
        )
        return {"status": "enqueued", "card_key": card_key, "order_sha256": order_sha, "queue": queue}


def evaluate_coverage_with_ratchet(
    *,
    card_key: str,
    bundle_pct: float,
    module_pcts: Mapping[str, float],
    ratchet: Mapping[str, Any] | None = None,
    added_exclusions: int = 0,
) -> dict[str, Any]:
    """Evaluate bundle and per-module coverage under the locked 85% floor or an active time-boxed baseline ratchet."""
    blocking: list[str] = []
    details: list[str] = []

    if added_exclusions > 0:
        blocking.append("coverage_exclusion_added")
        details.append(f"added_exclusions={added_exclusions}")

    ratchet_active = bool(ratchet and ratchet.get("active"))
    terminal_card = str((ratchet or {}).get("terminal_card") or "")
    use_ratchet = ratchet_active and card_key != terminal_card

    if use_ratchet and ratchet is not None:
        base_bundle = float(ratchet.get("baseline_bundle_pct", STANDARD_COVERAGE_FLOOR))
        base_mods: Mapping[str, float] = ratchet.get("baseline_modules") or {}
        if bundle_pct < base_bundle:
            blocking.append("coverage_ratchet_regression")
            details.append(f"bundle {bundle_pct:.1f}% < baseline {base_bundle:.1f}%")
        for mod, pct in module_pcts.items():
            if mod in base_mods:
                if float(pct) < float(base_mods[mod]):
                    if "coverage_ratchet_regression" not in blocking:
                        blocking.append("coverage_ratchet_regression")
                    details.append(f"module {mod} {pct:.1f}% < baseline {base_mods[mod]:.1f}%")
            else:
                if float(pct) < STANDARD_COVERAGE_FLOOR:
                    if "coverage_ge_85_new_module" not in blocking:
                        blocking.append("coverage_ge_85_new_module")
                    details.append(f"new module {mod} {pct:.1f}% < 85.0%")
    else:
        if bundle_pct < STANDARD_COVERAGE_FLOOR:
            blocking.append("coverage_ge_85_bundle_and_modules")
            details.append(f"bundle {bundle_pct:.1f}% < 85.0%")
        for mod, pct in module_pcts.items():
            if float(pct) < STANDARD_COVERAGE_FLOOR:
                if "coverage_ge_85_bundle_and_modules" not in blocking:
                    blocking.append("coverage_ge_85_bundle_and_modules")
                details.append(f"module {mod} {pct:.1f}% < 85.0%")

    return {"ok": not blocking, "blocking": blocking, "details": details}


def retire_ratchet_on_terminal_merge(
    store: Any,
    *,
    slug: str,
    card_key: str,
    ratchet: Mapping[str, Any],
    actor: str = "gate-b",
) -> dict[str, Any]:
    """Permanently deactivate the coverage ratchet in config_store (audited) when the terminal card merges."""
    updated_ratchet = {**dict(ratchet), "active": False}
    if card_key == str(ratchet.get("terminal_card") or ""):
        existing = store.get(slug)
        if existing is not None:
            store.upsert(
                slug,
                {**existing, "coverage_floor": STANDARD_COVERAGE_FLOOR},
                actor=actor,
                expected_version=existing["version"],
                reason=f"ratchet_retired_on_{card_key}_merge",
            )
    return updated_ratchet
