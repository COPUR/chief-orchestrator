"""ORCH-84 (linked to ORCH-82 & ORCH-81): Linux VM Gemini task intake pipeline.

Trace: ORCH-84 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-84 / UC-PLT-01 / PLT-FS-01 / PLT-F01
Gherkin: features/backlog/orch_84.feature

Three-stage governed intake inside the Linux VM agent-host:
  1. Gemini VM Draft (`draft_vm_task_intake`): reads the BA mapping chain, validates the
     7-segment business-readable Temporal workflow ID and ORCH-81 family namespace routing,
     and drafts a masked Kaneo card spec + short ORDERS v2 payload in `DRAFT_PENDING_EL_VALIDATION`
     state without materializing dispatchable order files.
  2. EL Validation (`validate_vm_task_intake`): enforces `vm.intake.validate` (`lead` role only)
     and strict author != validator separation of duties; on approval, atomically materializes
     the short `.md` and `.card.md` files and records the Kaneo card; on rejection, writes zero
     order files and permanently blocks dispatch.
  3. Orchestrator Dispatch (`dispatch_approved_vm_task_intake`): refuses unapproved or rejected
     drafts fail-closed and dispatches approved orders through ORCH-82 (`execute_routed_vm_dispatch`).
"""

from __future__ import annotations

import datetime as dt
from datetime import timedelta
import hashlib
import hmac
import json
import os
import pathlib
import re
import time
from typing import Any, Callable, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from . import auth as _auth
    from . import namespace_migration as _nm
    from . import vm_dispatch as _vmd
    from . import vm_dispatch_routing as _vdr
    from .mask import mask as _mask
    from .temporal_memory_audit import iter_jsonl_lines, read_last_nonempty_line

DRAFT_SCHEMA_VERSION = "vm-task-intake-draft-v1"
GENESIS_HASH = "0" * 64
_SAFE_DRAFT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")
_CARD_KEY_RE = re.compile(r"^[A-Z][A-Z0-9-]*-[0-9]+$")
_FORBIDDEN_DIRECTIVES = ("auto_approve", "auto_merge", "auto_deploy")
_REQUIRED_BA_FIELDS = (
    "family",
    "repository",
    "card_key",
    "title",
    "scope",
    "use_case_id",
    "feature_set_id",
    "feature_id",
    "gherkin_path",
    "use_case_slug",
    "feature_set_slug",
    "mvp_slug",
    "feature_slug",
    "version_slug",
    "activity_slug",
)
_INTAKE_HOOKS: dict[str, Any] = {}

VM_TASK_INTAKE_RETRY = RetryPolicy(
    maximum_attempts=2,
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=10),
    non_retryable_error_types=[
        "VmTaskIntakeError",
        "VmDispatchRoutingError",
        "NamespaceMigrationError",
        "InvalidFamilyError",
        "HoldBlockedError",
        "PortabilityError",
        "PermissionError",
    ],
)


class VmTaskIntakeError(RuntimeError):
    """Fail-closed domain error for Linux VM Gemini task intake governance."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def set_vm_task_intake_hooks(**hooks: Any) -> dict[str, Any]:
    """Register optional runtime/test adapters for Temporal activity execution."""
    for k, v in hooks.items():
        if v is not None:
            _INTAKE_HOOKS[k] = v
    return dict(_INTAKE_HOOKS)


def clear_vm_task_intake_hooks() -> None:
    """Clear registered VM task intake hooks."""
    _INTAKE_HOOKS.clear()


def _require_role(identity: Mapping[str, Any] | None, action: str) -> str:
    role = (identity or {}).get("role")
    actor = str((identity or {}).get("user") or "anonymous").strip() or "anonymous"
    if not _auth.can(str(role or ""), action):
        raise PermissionError(f"actor={actor!r} role={role!r} denied action={action!r}")
    return actor


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_canonical(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _enforce_io_budget(
    io_budget: Mapping[str, Any],
    *,
    reads: int,
    writes: int,
    network_calls: int = 0,
    latency_ms: float = 0.0,
) -> dict[str, Any]:
    usage = {
        "reads": int(reads),
        "writes": int(writes),
        "network_calls": int(network_calls),
        "latency_ms": round(float(latency_ms), 3),
    }
    if (
        usage["reads"] > int(io_budget["max_reads"])
        or usage["writes"] > int(io_budget["max_writes"])
        or usage["network_calls"] > int(io_budget["max_network_calls"])
        or usage["latency_ms"] > float(io_budget["max_latency_ms"])
    ):
        raise VmTaskIntakeError("io_budget_exceeded", f"vm task intake I/O budget exceeded: {usage}")
    return usage


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_json(path: pathlib.Path, obj: Mapping[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def _append_audit_entry(audit_path: pathlib.Path, payload: Mapping[str, Any]) -> tuple[int, int]:
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    reads = 0
    prev_hash = GENESIS_HASH
    if audit_path.is_file():
        reads += 1
        last = read_last_nonempty_line(audit_path)
        if last:
            prev_hash = str(json.loads(last)["entry_sha256"])
    body = dict(payload)
    body["prev_entry_sha256"] = prev_hash
    entry = dict(body)
    entry["entry_sha256"] = _sha256_canonical(body)
    with audit_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n")
    return reads, 1


def _scrubber(cfg: Mapping[str, Any]) -> Callable[[str], str]:
    secret = _vmd.load_vm_secret(str((cfg.get("vm_dispatch") or {}).get("kaneo_secret_file") or ""))

    def _scrub(val: Any) -> str:
        text = str(val or "")
        if secret:
            text = text.replace(secret, "[REDACTED]")
        return _mask(text)

    return _scrub


def _validate_ba_chain(ba_chain: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(ba_chain, Mapping):
        raise VmTaskIntakeError("invalid_ba_chain", "ba_chain must be a mapping")
    for bad in _FORBIDDEN_DIRECTIVES:
        if ba_chain.get(bad):
            raise VmTaskIntakeError(
                "forbidden_governance_directive",
                f"directive {bad!r} is forbidden; approvals, gates, PR merge, and deploy stay with EL and owner",
            )
    cleaned: dict[str, Any] = {}
    for k in _REQUIRED_BA_FIELDS:
        val = str(ba_chain.get(k) or "").strip()
        if not val:
            raise VmTaskIntakeError("invalid_ba_chain", f"missing required BA mapping field {k!r}")
        cleaned[k] = val
    cleaned["family"] = cleaned["family"].upper()
    cleaned["card_key"] = cleaned["card_key"].upper()
    if not _CARD_KEY_RE.match(cleaned["card_key"]):
        raise VmTaskIntakeError("invalid_ba_chain", f"invalid card_key {cleaned['card_key']!r}")
    cleaned["band"] = str(ba_chain.get("band") or "S2").strip().upper()
    cleaned["capability_tier"] = str(ba_chain.get("capability_tier") or "medium").strip().lower()
    cleaned["effort"] = str(ba_chain.get("effort") or "medium").strip().lower()
    cleaned["cosmic_cfp"] = int(ba_chain.get("cosmic_cfp") or 8)
    cleaned["story_points"] = int(ba_chain.get("story_points") or 3)
    if cleaned["cosmic_cfp"] < 1 or cleaned["story_points"] < 1:
        raise VmTaskIntakeError("invalid_ba_chain", "cosmic_cfp and story_points must be positive integers")
    return cleaned


def build_intake_workflow_id(ba_chain: Mapping[str, Any]) -> str:
    """Build canonical 7-segment business-readable Temporal workflow ID from BA chain slugs."""
    return _nm.format_readable_workflow_id(
        family=str(ba_chain["family"]).strip().lower(),
        use_case=str(ba_chain["use_case_slug"]).strip(),
        feature_set=str(ba_chain["feature_set_slug"]).strip(),
        mvp=str(ba_chain["mvp_slug"]).strip(),
        feature=str(ba_chain["feature_slug"]).strip(),
        version=str(ba_chain["version_slug"]).strip(),
        activity_slug=str(ba_chain["activity_slug"]).strip(),
    )


def _make_draft_id(family: str, card_key: str, attempt_key: str) -> str:
    idem = attempt_key or "1"
    digest = hashlib.sha256(f"{family}:{card_key}:{idem}".encode("utf-8")).hexdigest()[:20]
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", f"{family.lower()}-{card_key.lower()}-{idem}").strip("-")[:40]
    return f"{slug}-{digest}"


def _order_filenames(family: str, card_key: str) -> tuple[str, str, str]:
    fam_low = family.lower()
    card_slug = card_key.lower().replace("-", "_")
    stem = f"backlog-{fam_low}-{card_slug}"
    branch = f"feat/{card_slug}-backlog"
    return f"{stem}.md", f"{stem}.card.md", branch


def _render_order_and_card_markdown(
    ba: Mapping[str, Any],
    *,
    workflow_id: str,
    summary: str,
    bullets: list[str],
    scrub: Callable[[str], str],
) -> tuple[str, str]:
    order_fname, card_fname, branch = _order_filenames(ba["family"], ba["card_key"])
    _ = order_fname
    clean_title = scrub(ba["title"])
    clean_scope = scrub(ba["scope"])
    clean_summary = scrub(summary)
    bullet_lines = "\n".join(f"- [ ] {scrub(b)}" for b in bullets) if bullets else f"- [ ] {clean_scope}"

    order_md = (
        "ORDERS v2\n"
        f"Card: {ba['card_key']}\n"
        f"Family: {ba['family']}\n"
        f"Repository: {scrub(ba['repository'])}\n"
        f"Branch: {branch} (main)\n"
        f"UseCaseId: {scrub(ba['use_case_id'])}\n"
        f"FeatureSetId: {scrub(ba['feature_set_id'])}\n"
        f"FeatureId: {scrub(ba['feature_id'])}\n"
        f"Gherkin: {scrub(ba['gherkin_path'])}\n"
        f"Spec: {card_fname}\n"
        f"WorkflowId: {workflow_id}\n"
        f"CapabilityTier: {ba['capability_tier']}\n"
        f"Effort: {ba['effort']}\n"
        f"Band: {ba['band']}\n"
        f"Scope: {clean_title}. {clean_scope}\n"
        "Gates: Gherkin-first red-first TDD (RED locked on main before GREEN); "
        "0 tests deleted/skipped/weakened; coverage >= 85% bundle+per-module; "
        "Golden Principles v4.0; Twelve-Factor config; free self-hosted CI; "
        "strict anonymity (owner/roles only); PR to main only, 0 merge/approve/deploy/restart.\n"
    )

    card_md = (
        f"# {ba['card_key']}: {clean_title}\n\n"
        "## Use-case mapping\n"
        f"- Card: {ba['card_key']}\n"
        f"- Family: {ba['family']}\n"
        f"- Repository: {scrub(ba['repository'])}\n"
        f"- UseCaseId: {scrub(ba['use_case_id'])}\n"
        f"- FeatureSetId: {scrub(ba['feature_set_id'])}\n"
        f"- FeatureId: {scrub(ba['feature_id'])}\n"
        f"- Gherkin: {scrub(ba['gherkin_path'])}\n"
        f"- WorkflowId: {workflow_id}\n"
        "- Governance: Drafted by Gemini in Linux VM; EL validation required before ORCH-82 dispatch\n\n"
        "## Summary & Acceptance Criteria\n"
        f"{clean_summary}\n\n"
        f"{bullet_lines}\n\n"
        "## Size (COSMIC / ISO 19761)\n"
        f"- Total functional size (COSMIC / ISO 19761): {ba['cosmic_cfp']} CFP\n"
        f"- Separate squad estimate (Story Points, velocity-only): {ba['story_points']} SP\n"
    )
    return order_md, card_md


def _load_verified_draft(drafts_dir: pathlib.Path, draft_id: str) -> dict[str, Any]:
    did = str(draft_id or "").strip()
    if not _SAFE_DRAFT_ID_RE.match(did):
        raise VmTaskIntakeError("invalid_draft_id", f"unsafe draft_id: {draft_id!r}")
    path = drafts_dir / f"{did}.json"
    if not path.is_file():
        raise VmTaskIntakeError("draft_not_found", f"task intake draft not found: {did}")
    doc = json.loads(path.read_text(encoding="utf-8"))
    actual_sha = str(doc.get("draft_sha256") or "")
    body = {k: v for k, v in doc.items() if k != "draft_sha256"}
    if not hmac.compare_digest(actual_sha, _sha256_canonical(body)):
        raise VmTaskIntakeError("draft_tampered", f"task intake draft digest mismatch for {did}")
    return doc


def _save_signed_draft(drafts_dir: pathlib.Path, body: Mapping[str, Any]) -> dict[str, Any]:
    clean_body = {k: v for k, v in body.items() if k != "draft_sha256"}
    digest = _sha256_canonical(clean_body)
    stored = dict(clean_body)
    stored["draft_sha256"] = digest
    _atomic_write_json(drafts_dir / f"{clean_body['draft_id']}.json", stored)
    return stored


def draft_vm_task_intake(
    cfg: dict[str, Any],
    *,
    ba_chain: Mapping[str, Any],
    attempt_key: str = "",
    verified_namespaces: set[str],
    gemini_drafter: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    actor: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Draft a Kaneo card spec, short ORDERS v2 payload, and readable workflow ID in the Linux VM."""
    actor_user = _require_role(actor, "vm.intake.draft")
    vti_cfg = cfg["vm_task_intake"]
    if not vti_cfg.get("enabled"):
        raise VmTaskIntakeError("intake_disabled", "vm_task_intake.enabled is False")

    t0 = time.monotonic()
    ba = _validate_ba_chain(ba_chain)
    wf_id = build_intake_workflow_id(ba)
    routed_ns = _nm.route_new_workflow(
        cfg["namespace_routing_migration"],
        family=ba["family"],
        workflow_id=wf_id,
        verified_namespaces=verified_namespaces,
        actor=actor,
    )
    draft_id = _make_draft_id(ba["family"], ba["card_key"], attempt_key or "1")
    drafts_dir = pathlib.Path(str(vti_cfg["drafts_dir"]))
    draft_path = drafts_dir / f"{draft_id}.json"
    pre_ms = (time.monotonic() - t0) * 1000.0

    if draft_path.is_file():
        io_t0 = time.monotonic()
        existing = _load_verified_draft(drafts_dir, draft_id)
        usage = _enforce_io_budget(
            vti_cfg["io_budget"],
            reads=1,
            writes=0,
            latency_ms=pre_ms + (time.monotonic() - io_t0) * 1000.0,
        )
        return {**existing, "idempotent_replay": True, "io_usage": usage}

    scrub = _scrubber(cfg)
    summary = f"{ba['title']}: {ba['scope']}"
    bullets = [
        f"Deliver {ba['card_key']} for {ba['use_case_id']} / {ba['feature_id']}",
        f"Verify declarative Gherkin {ba['gherkin_path']} with red-first TDD and >=85% coverage",
    ]
    if gemini_drafter is not None:
        draft_out = gemini_drafter(dict(ba)) or {}
        for bad in _FORBIDDEN_DIRECTIVES:
            if draft_out.get(bad):
                raise VmTaskIntakeError(
                    "forbidden_governance_directive",
                    f"Gemini drafter output contained forbidden directive {bad!r}",
                )
        if draft_out.get("summary"):
            summary = str(draft_out["summary"])
        raw_bullets = draft_out.get("acceptance_bullets")
        if isinstance(raw_bullets, list) and raw_bullets:
            bullets = [str(x) for x in raw_bullets]

    order_md, card_md = _render_order_and_card_markdown(
        ba,
        workflow_id=wf_id,
        summary=summary,
        bullets=bullets,
        scrub=scrub,
    )

    io_t0 = time.monotonic()
    body = {
        "approved": False,
        "archive_namespace_read_only": routed_ns["archive_namespace_read_only"],
        "attempt_key": scrub(attempt_key or "1"),
        "ba_chain": {k: (scrub(v) if isinstance(v, str) else v) for k, v in ba.items()},
        "card_key": ba["card_key"],
        "card_spec_markdown": card_md,
        "card_spec_path": "",
        "conversation_id": "",
        "dispatch_receipt_id": "",
        "dispatch_receipt_sha256": "",
        "draft_id": draft_id,
        "drafted_at_utc": _utc_now_iso(),
        "drafted_by": scrub(actor_user),
        "family": routed_ns["family"],
        "kaneo_task_id": "",
        "mode": "pending_el_validation",
        "order_markdown": order_md,
        "order_path": "",
        "schema_version": DRAFT_SCHEMA_VERSION,
        "status": "DRAFT_PENDING_EL_VALIDATION",
        "target_namespace": routed_ns["target_namespace"],
        "task_queue": routed_ns["task_queue"],
        "validated_at_utc": "",
        "validated_by": "",
        "validation_notes": "",
        "workflow_id": wf_id,
    }
    stored = _save_signed_draft(drafts_dir, body)
    aud_reads, aud_writes = _append_audit_entry(
        pathlib.Path(str(vti_cfg["audit_log"])),
        payload={
            "actor_role": scrub(str((actor or {}).get("role") or "unknown")),
            "card_key": ba["card_key"],
            "draft_id": draft_id,
            "draft_sha256": stored["draft_sha256"],
            "event": "vm_task_intake_drafted",
            "family": routed_ns["family"],
            "status": stored["status"],
            "target_namespace": routed_ns["target_namespace"],
            "timestamp_utc": _utc_now_iso(),
            "workflow_id": wf_id,
        },
    )
    usage = _enforce_io_budget(
        vti_cfg["io_budget"],
        reads=aud_reads,
        writes=1 + aud_writes,
        latency_ms=pre_ms + (time.monotonic() - io_t0) * 1000.0,
    )
    return {**stored, "idempotent_replay": False, "io_usage": usage}


def validate_vm_task_intake(
    cfg: dict[str, Any],
    *,
    draft_id: str,
    decision: str,
    notes: str = "",
    kaneo_card_creator: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    actor: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """EL validation step: approves (materializing short order + card spec) or rejects a Gemini draft."""
    validator_user = _require_role(actor, "vm.intake.validate")
    vti_cfg = cfg["vm_task_intake"]
    if not vti_cfg.get("enabled"):
        raise VmTaskIntakeError("intake_disabled", "vm_task_intake.enabled is False")

    norm_dec = str(decision or "").strip().lower()
    if norm_dec not in ("approve", "reject"):
        raise VmTaskIntakeError("invalid_decision", f"decision must be 'approve' or 'reject', got {decision!r}")

    t0 = time.monotonic()
    drafts_dir = pathlib.Path(str(vti_cfg["drafts_dir"]))
    doc = _load_verified_draft(drafts_dir, draft_id)
    reads = 1
    scrub = _scrubber(cfg)

    if scrub(validator_user) == doc.get("drafted_by"):
        raise VmTaskIntakeError(
            "self_approval_forbidden",
            "EL validator must be distinct from the drafting actor",
        )

    if norm_dec == "approve" and doc["status"] in ("APPROVED_FOR_DISPATCH", "DISPATCHED"):
        usage = _enforce_io_budget(
            vti_cfg["io_budget"],
            reads=reads,
            writes=0,
            latency_ms=(time.monotonic() - t0) * 1000.0,
        )
        return {**doc, "idempotent_replay": True, "io_usage": usage}
    if norm_dec == "reject" and doc["status"] == "REJECTED_BY_EL":
        usage = _enforce_io_budget(
            vti_cfg["io_budget"],
            reads=reads,
            writes=0,
            latency_ms=(time.monotonic() - t0) * 1000.0,
        )
        return {**doc, "idempotent_replay": True, "io_usage": usage}
    if doc["status"] != "DRAFT_PENDING_EL_VALIDATION":
        raise VmTaskIntakeError(
            "invalid_state_transition",
            f"cannot apply decision={norm_dec!r} when draft status is {doc['status']!r}",
        )

    pre_ms = (time.monotonic() - t0) * 1000.0
    updated = dict(doc)
    updated["validated_by"] = scrub(validator_user)
    updated["validated_at_utc"] = _utc_now_iso()
    updated["validation_notes"] = scrub(notes)

    writes = 0
    if norm_dec == "reject":
        io_t0 = time.monotonic()
        updated["approved"] = False
        updated["status"] = "REJECTED_BY_EL"
        updated["mode"] = "rejected_by_el"
        stored = _save_signed_draft(drafts_dir, updated)
        writes += 1
        aud_r, aud_w = _append_audit_entry(
            pathlib.Path(str(vti_cfg["audit_log"])),
            payload={
                "actor_role": scrub(str((actor or {}).get("role") or "lead")),
                "card_key": doc["card_key"],
                "draft_id": doc["draft_id"],
                "draft_sha256": stored["draft_sha256"],
                "event": "vm_task_intake_rejected_by_el",
                "family": doc["family"],
                "status": stored["status"],
                "target_namespace": doc["target_namespace"],
                "timestamp_utc": _utc_now_iso(),
                "workflow_id": doc["workflow_id"],
            },
        )
        usage = _enforce_io_budget(
            vti_cfg["io_budget"],
            reads=reads + aud_r,
            writes=writes + aud_w,
            latency_ms=pre_ms + (time.monotonic() - io_t0) * 1000.0,
        )
        return {**stored, "idempotent_replay": False, "io_usage": usage}

    kaneo_task_id = doc.get("kaneo_task_id") or ""
    if kaneo_card_creator is not None:
        card_res = kaneo_card_creator(
            {
                "card_key": doc["card_key"],
                "family": doc["family"],
                "title": doc["ba_chain"]["title"],
                "card_spec_markdown": doc["card_spec_markdown"],
                "workflow_id": doc["workflow_id"],
            }
        ) or {}
        if card_res.get("task_id"):
            kaneo_task_id = scrub(str(card_res["task_id"]))

    io_t0 = time.monotonic()
    orders_dir = pathlib.Path(str(vti_cfg["orders_dir"]))
    order_fname, card_fname, _ = _order_filenames(doc["family"], doc["card_key"])
    order_path = orders_dir / order_fname
    card_path = orders_dir / card_fname
    _atomic_write_text(order_path, str(doc["order_markdown"]))
    _atomic_write_text(card_path, str(doc["card_spec_markdown"]))
    writes += 2

    updated["approved"] = True
    updated["status"] = "APPROVED_FOR_DISPATCH"
    updated["mode"] = "approved_for_dispatch"
    updated["order_path"] = str(order_path)
    updated["card_spec_path"] = str(card_path)
    updated["kaneo_task_id"] = kaneo_task_id
    stored = _save_signed_draft(drafts_dir, updated)
    writes += 1

    aud_r, aud_w = _append_audit_entry(
        pathlib.Path(str(vti_cfg["audit_log"])),
        payload={
            "actor_role": scrub(str((actor or {}).get("role") or "lead")),
            "card_key": doc["card_key"],
            "draft_id": doc["draft_id"],
            "draft_sha256": stored["draft_sha256"],
            "event": "vm_task_intake_approved_by_el",
            "family": doc["family"],
            "status": stored["status"],
            "target_namespace": doc["target_namespace"],
            "timestamp_utc": _utc_now_iso(),
            "workflow_id": doc["workflow_id"],
        },
    )
    usage = _enforce_io_budget(
        vti_cfg["io_budget"],
        reads=reads + aud_r,
        writes=writes + aud_w,
        latency_ms=pre_ms + (time.monotonic() - io_t0) * 1000.0,
    )
    return {**stored, "idempotent_replay": False, "io_usage": usage}


def dispatch_approved_vm_task_intake(
    cfg: dict[str, Any],
    *,
    draft_id: str,
    verified_namespaces: set[str],
    dispatch_runner: Callable[..., Any] | None = None,
    kaneo_poster: Callable[..., dict[str, Any]] | None = None,
    actor: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Dispatch an EL-approved task intake order through ORCH-82 routed Linux VM chief dispatch."""
    _require_role(actor, "vm.intake.dispatch")
    vti_cfg = cfg["vm_task_intake"]
    if not vti_cfg.get("enabled"):
        raise VmTaskIntakeError("intake_disabled", "vm_task_intake.enabled is False")

    t0 = time.monotonic()
    drafts_dir = pathlib.Path(str(vti_cfg["drafts_dir"]))
    doc = _load_verified_draft(drafts_dir, draft_id)
    reads = 1

    if doc["status"] == "DISPATCHED":
        usage = _enforce_io_budget(
            vti_cfg["io_budget"],
            reads=reads,
            writes=0,
            latency_ms=(time.monotonic() - t0) * 1000.0,
        )
        return {**doc, "idempotent_replay": True, "io_usage": usage}

    if doc["status"] != "APPROVED_FOR_DISPATCH" or not doc.get("approved"):
        raise VmTaskIntakeError(
            "unapproved_draft_dispatch_forbidden",
            f"draft {draft_id!r} has status={doc['status']!r}; EL approval is mandatory before dispatch",
        )

    order_path = pathlib.Path(str(doc.get("order_path") or ""))
    if not order_path.is_file():
        raise VmTaskIntakeError("missing_approved_order", f"approved order file missing: {order_path}")
    pre_ms = (time.monotonic() - t0) * 1000.0

    dispatch_res = _vdr.execute_routed_vm_dispatch(
        cfg,
        family=doc["family"],
        order_path=str(order_path),
        card_key=doc["card_key"],
        attempt_key=str(doc["attempt_key"]),
        task_id=str(doc.get("kaneo_task_id") or ""),
        workflow_id=doc["workflow_id"],
        verified_namespaces=verified_namespaces,
        runner=dispatch_runner,
        kaneo_poster=kaneo_poster,
        actor=actor,
    )

    io_t0 = time.monotonic()
    scrub = _scrubber(cfg)
    updated = dict(doc)
    updated["status"] = "DISPATCHED"
    updated["mode"] = str(dispatch_res.get("mode") or "vm_dispatch")
    updated["conversation_id"] = scrub(str(dispatch_res.get("conversation_id") or ""))
    updated["dispatch_receipt_id"] = str(dispatch_res.get("receipt_id") or "")
    updated["dispatch_receipt_sha256"] = str(dispatch_res.get("receipt_sha256") or "")
    stored = _save_signed_draft(drafts_dir, updated)

    aud_r, aud_w = _append_audit_entry(
        pathlib.Path(str(vti_cfg["audit_log"])),
        payload={
            "actor_role": scrub(str((actor or {}).get("role") or "orchestrator")),
            "card_key": doc["card_key"],
            "dispatch_receipt_id": updated["dispatch_receipt_id"],
            "draft_id": doc["draft_id"],
            "draft_sha256": stored["draft_sha256"],
            "event": "vm_task_intake_dispatched_via_orch82",
            "family": doc["family"],
            "mode": updated["mode"],
            "status": stored["status"],
            "target_namespace": doc["target_namespace"],
            "timestamp_utc": _utc_now_iso(),
            "workflow_id": doc["workflow_id"],
        },
    )
    usage = _enforce_io_budget(
        vti_cfg["io_budget"],
        reads=reads + aud_r,
        writes=1 + aud_w,
        latency_ms=pre_ms + (time.monotonic() - io_t0) * 1000.0,
    )
    return {**stored, "idempotent_replay": bool(dispatch_res.get("idempotent_replay", False)), "io_usage": usage}


def read_vm_task_intake_draft(
    vti_cfg: Mapping[str, Any],
    *,
    draft_id: str,
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Read and SHA-256 verify a stored VM task intake draft."""
    _require_role(actor, "vm.intake.read")
    t0 = time.monotonic()
    doc = _load_verified_draft(pathlib.Path(str(vti_cfg["drafts_dir"])), draft_id)
    usage = _enforce_io_budget(
        vti_cfg["io_budget"],
        reads=1,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    return {**doc, "io_usage": usage}


def verify_vm_task_intake_audit_chain(
    vti_cfg: Mapping[str, Any],
    *,
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Stream-verify the local VM task intake audit log hash chain within I/O budget."""
    _require_role(actor, "vm.intake.read")
    t0 = time.monotonic()
    audit_path = pathlib.Path(str(vti_cfg["audit_log"]))
    reads = 0
    count = 0
    expected_prev = GENESIS_HASH
    if audit_path.is_file():
        reads += 1
        for line in iter_jsonl_lines(audit_path):
            obj = json.loads(line)
            actual_sha = str(obj.get("entry_sha256") or "")
            body = {k: v for k, v in obj.items() if k != "entry_sha256"}
            if body.get("prev_entry_sha256") != expected_prev or not hmac.compare_digest(
                actual_sha, _sha256_canonical(body)
            ):
                raise VmTaskIntakeError(
                    "audit_chain_tampered",
                    f"tampered vm task intake audit log at entry {count + 1}",
                )
            expected_prev = actual_sha
            count += 1
    usage = _enforce_io_budget(
        vti_cfg["io_budget"],
        reads=reads,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    return {"valid": True, "entries": count, "head_sha256": expected_prev, "io_usage": usage}


@activity.defn(name="draft_vm_task_intake_activity")
def draft_vm_task_intake_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Temporal activity running Stage 1 Gemini VM task drafting."""
    verified = set(_INTAKE_HOOKS.get("verified_namespaces") or payload.get("verified_namespaces") or ())
    return draft_vm_task_intake(
        payload["cfg"],
        ba_chain=payload["ba_chain"],
        attempt_key=str(payload.get("attempt_key") or ""),
        verified_namespaces=verified,
        gemini_drafter=_INTAKE_HOOKS.get("gemini_drafter"),
        actor=payload.get("actor"),
    )


@activity.defn(name="validate_vm_task_intake_activity")
def validate_vm_task_intake_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Temporal activity running Stage 2 EL validation and approval/rejection."""
    return validate_vm_task_intake(
        payload["cfg"],
        draft_id=str(payload["draft_id"]),
        decision=str(payload["decision"]),
        notes=str(payload.get("notes") or ""),
        kaneo_card_creator=_INTAKE_HOOKS.get("kaneo_card_creator"),
        actor=payload.get("actor"),
    )


@activity.defn(name="dispatch_approved_vm_task_intake_activity")
def dispatch_approved_vm_task_intake_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Temporal activity running Stage 3 ORCH-82 routed VM dispatch for an EL-approved draft."""
    verified = set(_INTAKE_HOOKS.get("verified_namespaces") or payload.get("verified_namespaces") or ())
    return dispatch_approved_vm_task_intake(
        payload["cfg"],
        draft_id=str(payload["draft_id"]),
        verified_namespaces=verified,
        dispatch_runner=_INTAKE_HOOKS.get("dispatch_runner"),
        kaneo_poster=_INTAKE_HOOKS.get("kaneo_poster"),
        actor=payload.get("actor"),
    )


@workflow.defn(name="VmGeminiTaskIntakeWorkflow")
class VmGeminiTaskIntakeWorkflow:
    """Deterministic Temporal workflow orchestrating ORCH-84 Gemini VM task intake -> EL validation -> ORCH-82 dispatch."""

    def __init__(self) -> None:
        self._stage = "initializing"
        self._draft_id = ""
        self._workflow_id = ""
        self._approved = False
        self._dispatch_receipt_id = ""
        self._el_decision_payload: dict[str, Any] | None = None

    @workflow.signal
    def el_decision(self, payload: dict[str, Any]) -> None:
        if self._el_decision_payload is None and isinstance(payload, dict):
            self._el_decision_payload = dict(payload)

    @workflow.query
    def intake_status(self) -> dict[str, Any]:
        return {
            "approved": self._approved,
            "dispatch_receipt_id": self._dispatch_receipt_id,
            "draft_id": self._draft_id,
            "stage": self._stage,
            "workflow_id": self._workflow_id,
        }

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        cfg = payload["cfg"]
        self._stage = "drafting"
        draft_res = await workflow.execute_activity(
            draft_vm_task_intake_activity,
            {
                "cfg": cfg,
                "ba_chain": payload["ba_chain"],
                "attempt_key": payload.get("attempt_key") or "",
                "verified_namespaces": payload.get("verified_namespaces") or [],
                "actor": payload.get("drafter_actor"),
            },
            start_to_close_timeout=timedelta(seconds=120),
            retry_policy=VM_TASK_INTAKE_RETRY,
        )
        self._draft_id = str(draft_res["draft_id"])
        self._workflow_id = str(draft_res["workflow_id"])

        if payload.get("el_decision") and self._el_decision_payload is None:
            self._el_decision_payload = dict(payload["el_decision"])

        if self._el_decision_payload is None:
            self._stage = "awaiting_el_decision"
            wait_s = int((cfg.get("vm_task_intake") or {}).get("approval_wait_timeout_s") or 3600)
            await workflow.wait_condition(
                lambda: self._el_decision_payload is not None,
                timeout=timedelta(seconds=wait_s),
            )

        self._stage = "validating"
        dec = self._el_decision_payload or {}
        val_res = await workflow.execute_activity(
            validate_vm_task_intake_activity,
            {
                "cfg": cfg,
                "draft_id": self._draft_id,
                "decision": dec.get("decision") or "",
                "notes": dec.get("notes") or "",
                "actor": dec.get("actor"),
            },
            start_to_close_timeout=timedelta(seconds=60),
            retry_policy=VM_TASK_INTAKE_RETRY,
        )
        self._approved = bool(val_res.get("approved", False))
        if val_res.get("status") == "REJECTED_BY_EL":
            self._stage = "rejected_by_el"
            return val_res

        self._stage = "dispatching"
        disp_res = await workflow.execute_activity(
            dispatch_approved_vm_task_intake_activity,
            {
                "cfg": cfg,
                "draft_id": self._draft_id,
                "verified_namespaces": payload.get("verified_namespaces") or [],
                "actor": payload.get("dispatch_actor") or payload.get("drafter_actor"),
            },
            start_to_close_timeout=timedelta(seconds=900),
            retry_policy=VM_TASK_INTAKE_RETRY,
        )
        self._dispatch_receipt_id = str(disp_res.get("dispatch_receipt_id") or "")
        self._stage = "dispatched"
        return disp_res
