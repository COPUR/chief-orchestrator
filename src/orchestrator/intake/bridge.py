"""UC-PLT-03 / PLT-FS-03 / PLT-F03: Automated Kaneo Intake Bridge to VM ChiefWorkflows.

Flow:
  mapped Kaneo card -> Gemini-drafted order file -> EL SHA-256-bound approval ->
  ChiefWorkflow.enqueue({card_key, order_path, attempt_key, task_id}) -> vm_dispatch.

Zero self-approval path: this module ONLY reads EL approval records; it never writes them.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
from typing import Any, Callable

REQUIRED_MAPPING_FIELDS = ("UseCaseId", "FeatureSetId", "FeatureId", "Gherkin", "WorkflowIdPattern")

# Five live Linux VM families (DEN excluded; DEN stays on its Mac poller).
VM_INTAKE_FAMILIES: dict[str, dict[str, str]] = {
    "CON": {
        "chief": "CON",
        "kaneo_project": "CON",
        "queue": "chief-con",
        "chief_workflow_id": "chief-CON",
        "repo": "COPUR/consent-management-service",
    },
    "LEND": {
        "chief": "LEND",
        "kaneo_project": "ELMS",
        "queue": "chief-lend",
        "chief_workflow_id": "chief-LEND",
        "repo": "COPUR/p2p-lending-platform",
    },
    "PLT": {
        "chief": "PLT",
        "kaneo_project": "PLT",
        "queue": "chief-plt",
        "chief_workflow_id": "chief-PLT",
        "repo": "COPUR/chief-orchestrator",
    },
    "OPF": {
        "chief": "OPF",
        "kaneo_project": "OPF",
        "queue": "chief-opf",
        "chief_workflow_id": "chief-OPF",
        "repo": "COPUR/open-finance-platform",
    },
    "MSF": {
        "chief": "MSF",
        "kaneo_project": "MSF",
        "queue": "chief-msf",
        "chief_workflow_id": "chief-MSF",
        "repo": "COPUR/merchant-settlement-fees",
    },
}

_FIELD_RE = {
    field: re.compile(rf"(?im)^\s*[-*]\s*\*?\*?{field}:?\*?\*?\s*:?\s*`?([^`\n]+?)`?(?:\s*\(.*\))?\s*$")
    for field in REQUIRED_MAPPING_FIELDS
}


class MappingGapError(ValueError):
    """Raised when a Kaneo card lacks mandatory ## Use-case mapping links (fail closed)."""


def parse_use_case_mapping(description: str) -> dict[str, Any]:
    """Parse ## Use-case mapping fields from a Kaneo card description."""
    text = str(description or "")
    if "## use-case mapping" not in text.lower():
        return {"ok": False, "mapping": {}, "missing": list(REQUIRED_MAPPING_FIELDS), "reason": "blocked: mapping gap (missing ## Use-case mapping section)"}
    found: dict[str, str] = {}
    missing: list[str] = []
    for field, rx in _FIELD_RE.items():
        m = rx.search(text)
        val = m.group(1).strip() if m else ""
        if val:
            found[field] = val
        else:
            missing.append(field)
    if missing:
        return {"ok": False, "mapping": found, "missing": missing, "reason": f"blocked: mapping gap (missing {', '.join(missing)})"}
    return {"ok": True, "mapping": found, "missing": [], "reason": "ok"}


def require_use_case_mapping(description: str) -> dict[str, str]:
    parsed = parse_use_case_mapping(description)
    if not parsed["ok"]:
        raise MappingGapError(parsed["reason"])
    return parsed["mapping"]


def order_file_sha256(order_path: str | pathlib.Path) -> str:
    p = pathlib.Path(os.path.expanduser(str(order_path)))
    return hashlib.sha256(p.read_bytes()).hexdigest()


def verify_el_approval(
    approvals_file: str | pathlib.Path,
    *,
    card_key: str,
    order_path: str | pathlib.Path,
) -> dict[str, Any]:
    """Verify an EL-authored approval record bound to (card_key, order_path, order_sha256). Read-only."""
    p_order = pathlib.Path(os.path.expanduser(str(order_path)))
    if not p_order.exists():
        return {"approved": False, "status": "missing_order_file", "order_sha256": ""}
    actual_sha = order_file_sha256(p_order)
    p_app = pathlib.Path(os.path.expanduser(str(approvals_file)))
    if not p_app.exists():
        return {"approved": False, "status": "waiting_el_approval", "order_sha256": actual_sha}
    records = json.loads(p_app.read_text(encoding="utf-8"))
    rec = records.get(card_key)
    if not isinstance(rec, dict) or not rec.get("approved_by"):
        return {"approved": False, "status": "waiting_el_approval", "order_sha256": actual_sha}
    if str(rec.get("order_sha256") or "") != actual_sha:
        return {"approved": False, "status": "approval_sha_mismatch", "order_sha256": actual_sha}
    return {"approved": True, "status": "approved", "order_sha256": actual_sha, "approved_by": rec["approved_by"]}


def should_colocate_intake(worker_queue: str, *, colocate_on: str = "chief-plt") -> bool:
    """Return True only for the single designated VM poller queue."""
    return bool(colocate_on) and str(worker_queue).strip() == str(colocate_on).strip()


def _resolve_family(project_slug: str, families: dict[str, dict[str, str]]) -> dict[str, str] | None:
    slug = str(project_slug or "").strip().upper()
    for fam_key, spec in (families or {}).items():
        if slug in (fam_key.upper(), str(spec.get("kaneo_project", "")).upper()):
            return spec
    return None


def _load_dedupe(path: pathlib.Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _save_dedupe(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def bridge_card_to_chief(
    *,
    card: dict[str, Any],
    order_path: str | pathlib.Path,
    approvals_file: str | pathlib.Path,
    dedupe_file: str | pathlib.Path,
    families: dict[str, dict[str, str]] | None = None,
    signaller: Callable[[str, str, dict[str, Any], str], Any],
) -> dict[str, Any]:
    """Validate mapping + EL SHA-256 approval, dedupe idempotently, and enqueue onto ChiefWorkflow."""
    card_key = str(card.get("card_key") or "").strip()
    task_id = str(card.get("task_id") or "").strip()
    project = str(card.get("project") or "").strip()
    mapping = require_use_case_mapping(str(card.get("description") or ""))

    fam = _resolve_family(project, families if families is not None else VM_INTAKE_FAMILIES)
    if fam is None:
        return {"action": "refused_unconfigured_family", "card_key": card_key, "project": project}

    app = verify_el_approval(approvals_file, card_key=card_key, order_path=order_path)
    if not app["approved"]:
        return {"action": app["status"], "card_key": card_key, "order_sha256": app["order_sha256"]}

    sha = app["order_sha256"]
    dedupe_key = f"{card_key}:{sha}"
    attempt_key = f"{card_key}:{sha[:12]}"
    dp = pathlib.Path(os.path.expanduser(str(dedupe_file)))
    store = _load_dedupe(dp)
    if dedupe_key in store:
        return {"action": "duplicate_already_enqueued", "card_key": card_key, "attempt_key": attempt_key}

    payload = {
        "card_key": card_key,
        "order_path": str(order_path),
        "attempt_key": attempt_key,
        "task_id": task_id,
    }
    signaller(fam["chief_workflow_id"], "enqueue", payload, fam["queue"])
    store[dedupe_key] = {"card_key": card_key, "attempt_key": attempt_key, "workflow_id": fam["chief_workflow_id"], "use_case": mapping["UseCaseId"]}
    _save_dedupe(dp, store)
    return {"action": "enqueued", "card_key": card_key, "workflow_id": fam["chief_workflow_id"], "attempt_key": attempt_key}
