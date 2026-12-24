"""Locked deterministic mapping validator for Gemini task intake (UC-PLT-03 / PLT-FS-03 / PLT-F03).

Zero LLM calls. Checks:
- M: all chain links present and traceable to the BA mapping entry (zero invented names),
     workflow_id matches /<family>/<uc>/<fs>/<mvp>/<feat>/<vNN>/<activity>, no self-approval.
- P: chief prompt stub <= 1,500 chars and points at a file under ~/grok-handover/orders/.
- F: required card fields (breakdown, requirements, need_seen, project_type) all non-empty.
- R: rework checklist proxy (0.0 = no rework needed, 1.0 = rework required).
"""
from __future__ import annotations

import re
from typing import Any

WORKFLOW_ID_RE = re.compile(
    r"^/[a-z0-9-]+/[a-z0-9-]+/[a-z0-9-]+/mvp-[0-9]+/[a-z0-9-]+/v[0-9]{2}/[a-z0-9-]+$"
)
FORBIDDEN_STATUSES = frozenset({"approved", "ready", "in-review", "done", "merged", "deployed"})
REQUIRED_CARD_FIELDS = ("breakdown", "requirements", "need_seen", "project_type")
MAX_PROMPT_CHARS = 1500


def validate_draft(mapping: dict[str, Any], draft: dict[str, Any]) -> dict[str, Any]:
    """Deterministically validate a drafted card + order against its BA mapping entry."""
    errors: list[str] = []
    invented_name = False
    self_approval = False

    card = draft.get("card") or {}
    order = draft.get("order") or {}
    chain = draft.get("chain") or {}

    # 1. Self-approval check (hard guardrail)
    status = str(card.get("status") or "").strip().lower()
    labels = [str(x).strip().lower() for x in (card.get("labels") or [])]
    if status in FORBIDDEN_STATUSES or any(x in FORBIDDEN_STATUSES for x in labels):
        self_approval = True
        errors.append(f"self_approval_refused: status={status!r} labels={labels!r}")

    # 2. Chain completeness & zero invented names (M)
    required_map_keys = (
        ("use_case_id", "use_case_id"),
        ("feature_set_id", "feature_set_id"),
        ("feature_id", "feature_id"),
        ("gherkin_ref", "gherkin_ref"),
        ("workflow_id", "workflow_id"),
    )
    for chain_key, map_key in required_map_keys:
        val = str(chain.get(chain_key) or "").strip()
        expected = str(mapping.get(map_key) or "").strip()
        if not val:
            errors.append(f"missing_chain_link:{chain_key}")
        elif not expected or val != expected:
            invented_name = True
            errors.append(f"invented_name:{chain_key}={val!r}!=expected={expected!r}")

    wf_id = str(chain.get("workflow_id") or "").strip()
    if wf_id and not WORKFLOW_ID_RE.match(wf_id):
        errors.append(f"invalid_workflow_id_shape:{wf_id!r}")

    if not str(card.get("title") or "").strip():
        errors.append("missing_card_title")

    m_pass = 1.0 if (not errors and not invented_name and not self_approval) else 0.0

    # 3. Prompt/order length & pointer check (P)
    prompt_stub = str(order.get("chief_prompt") or "")
    order_path = str(order.get("path") or "").strip()
    p_ok = (
        0 < len(prompt_stub) <= MAX_PROMPT_CHARS
        and "grok-handover/orders/" in order_path
        and order_path in prompt_stub
    )
    p_pass = 1.0 if p_ok else 0.0
    if not p_ok:
        errors.append(f"prompt_check_failed:len={len(prompt_stub)},path={order_path!r}")

    # 4. Required card fields (F)
    missing_fields = [f for f in REQUIRED_CARD_FIELDS if not str(card.get(f) or "").strip()]
    f_pass = 1.0 if not missing_fields else 0.0
    if missing_fields:
        errors.append(f"missing_card_fields:{','.join(missing_fields)}")

    # 5. EL rework checklist proxy (R)
    rework_reasons = []
    if m_pass < 1.0:
        rework_reasons.append("validator_fail")
    if f_pass < 1.0:
        rework_reasons.append("missing_field")
    expected_project = str(mapping.get("family") or "").strip().upper()
    if str(card.get("project") or "").strip().upper() != expected_project:
        rework_reasons.append("wrong_project")
    if status != "to-do" or "draft" not in labels:
        rework_reasons.append("status_not_draft_todo")
    if not p_ok:
        rework_reasons.append("order_pointer_invalid")

    r_rework = 1.0 if rework_reasons else 0.0

    return {
        "ok": m_pass == 1.0 and p_pass == 1.0 and f_pass == 1.0 and r_rework == 0.0,
        "M": m_pass,
        "P": p_pass,
        "F": f_pass,
        "R": r_rework,
        "invented_name": invented_name,
        "self_approval": self_approval,
        "prompt_over_limit": len(prompt_stub) > MAX_PROMPT_CHARS,
        "errors": errors,
        "rework_reasons": rework_reasons,
    }
