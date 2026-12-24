"""Gemini task intake in the Linux VM (UC-PLT-03 / PLT-FS-03 / PLT-F03).

Drafts a Kaneo card (status=to-do, label=draft) and a short ORDERS v2 order file
from a BA mapping entry, validates deterministically, and hands off to ORCH-82
VM dispatch only after Engineering Lead approval and only when gemini_intake.enabled is True.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
from typing import Any

from .. import vm_dispatch as VMD

REQUIRED_MAPPING_KEYS = (
    "family",
    "use_case_id",
    "feature_set_id",
    "feature_id",
    "gherkin_ref",
    "workflow_id",
    "summary",
)

PROMPT_TEMPLATE = (
    "ORDERS v2 (COPUR Gemini squad; VM intake drafter).\n"
    "FAMILY: {family} (rules: ~/grok-handover/orders/rules/RULES-{family}.md)\n"
    "TASK: {order_path}\n"
    "CHAIN: {use_case_id} -> {feature_set_id} -> {feature_id} -> {gherkin_ref} -> {workflow_id}\n"
    "SUMMARY: {summary}\n"
    "ASK: Reply with one status line only.\n"
)


class MappingGapError(ValueError):
    """Raised when a required BA mapping field is missing (fail closed)."""


class ApprovalRequiredError(PermissionError):
    """Raised when hand-off is attempted without Engineering Lead approval."""


def _validate_mapping_entry(mapping: dict[str, Any]) -> None:
    missing = [k for k in REQUIRED_MAPPING_KEYS if not str(mapping.get(k) or "").strip()]
    if missing:
        raise MappingGapError(f"blocked: mapping gap (missing {', '.join(missing)})")


def build_order_path(mapping: dict[str, Any]) -> str:
    fam = str(mapping["family"]).strip().lower()
    fid = str(mapping["feature_id"]).strip().lower()
    return f"~/grok-handover/orders/{fam}-{fid}-draft-order.md"


def build_intake_prompt(mapping: dict[str, Any], order_path: str) -> str:
    return PROMPT_TEMPLATE.format(
        family=str(mapping["family"]).strip().upper(),
        order_path=order_path,
        use_case_id=str(mapping["use_case_id"]).strip(),
        feature_set_id=str(mapping["feature_set_id"]).strip(),
        feature_id=str(mapping["feature_id"]).strip(),
        gherkin_ref=str(mapping["gherkin_ref"]).strip(),
        workflow_id=str(mapping["workflow_id"]).strip(),
        summary=str(mapping["summary"]).strip(),
    )


def draft_from_mapping(mapping: dict[str, Any], *, seed: int = 0) -> dict[str, Any]:
    """Draft a Kaneo card (status=to-do, label=draft) and order file from a BA mapping entry."""
    _validate_mapping_entry(mapping)
    fam = str(mapping["family"]).strip().upper()
    uc_id = str(mapping["use_case_id"]).strip()
    fs_id = str(mapping["feature_set_id"]).strip()
    f_id = str(mapping["feature_id"]).strip()
    gherkin = str(mapping["gherkin_ref"]).strip()
    wf_id = str(mapping["workflow_id"]).strip()
    summary = str(mapping["summary"]).strip()
    title = str(mapping.get("feature_title") or mapping.get("use_case_title") or f_id).strip()
    project_type = str(mapping.get("project_type") or "platform").strip()

    order_path = build_order_path(mapping)
    chief_prompt = build_intake_prompt(mapping, order_path)
    order_content = (
        f"# Draft Order: {fam} - {f_id} ({uc_id})\n\n"
        f"- Chain: {uc_id} -> {fs_id} -> {f_id} -> {gherkin} -> {wf_id}\n"
        f"- Summary: {summary}\n"
        f"- Rules: TDD first, >=85% coverage, VM portable, no secrets printed.\n"
        f"- Seed: {seed}\n"
    )
    card = {
        "project": fam,
        "title": f"[{f_id}] {title}",
        "status": "to-do",
        "labels": ["draft"],
        "breakdown": f"1. TDD tests for {gherkin}. 2. Implement {f_id}. 3. Verify CI and coverage >= 85%.",
        "requirements": f"Implement {uc_id} / {fs_id} / {f_id} ({wf_id}) per BA mapping.",
        "need_seen": summary,
        "project_type": project_type,
    }
    draft = {
        "chain": {
            "use_case_id": uc_id,
            "feature_set_id": fs_id,
            "feature_id": f_id,
            "gherkin_ref": gherkin,
            "workflow_id": wf_id,
        },
        "card": card,
        "order": {
            "path": order_path,
            "chief_prompt": chief_prompt,
            "content": order_content,
        },
    }
    prompt_sha = hashlib.sha256(chief_prompt.encode("utf-8")).hexdigest()[:16]
    return {
        "intake_prompt": chief_prompt,
        "prompt_sha256": prompt_sha,
        "draft": draft,
    }


def handoff_after_el_approval(
    cfg: dict[str, Any],
    mapping: dict[str, Any],
    *,
    order_path: str,
    el_approved: bool,
    card_key: str = "",
    task_id: str = "",
    attempt_key: str = "",
    runner=None,
    kaneo_transport=None,
) -> dict[str, Any]:
    """Hand off an EL-approved draft order to ORCH-82 VM dispatch (behind gemini_intake.enabled)."""
    if not bool((cfg.get("gemini_intake") or {}).get("enabled", False)):
        return {"action": "disabled_flag_off", "mode": "legacy"}
    if not el_approved:
        raise ApprovalRequiredError("Engineering Lead approval is required before Orchestrator hand-off")
    _validate_mapping_entry(mapping)
    return VMD.dispatch_vm_chief_order(
        cfg=cfg,
        family=str(mapping["family"]).strip().upper(),
        order_path=order_path,
        card_key=card_key,
        attempt_key=attempt_key,
        task_id=task_id,
        runner=runner,
        kaneo_transport=kaneo_transport,
    )
