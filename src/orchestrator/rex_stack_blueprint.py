"""ORCH-79: Rex + Tailscale + agy session stack blueprint verifier and owner install gate.

Trace: ORCH-79 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-79
Gherkin: features/backlog/orch_79.feature

Verifies the docs-only blueprint and templates adapting Rex + Tailscale + agy to
chief-orchestrator (Gemini chiefs, Temporal, Kaneo, Telegram bridge, Gate A/B):
  1. Read-only Rex, agy, and Tailscale capability baseline with zero host mutations.
  2. Architecture diagram (Mermaid) in `README.md`.
  3. Zero-open-firewall-port hardening checklist (rejects wildcard binds and port opens).
  4. Templates (`init.lua`, `agy-hooks.json`, `chief-status-SKILL.md`, `gate-guard.py`).
  5. Turkish summary (`OZET.tr.md`).
  6. `Chatlon` Java 25 LTS + Spring Boot + PostgreSQL + BIAN Control Record validation
     slice specification (replacing Go) with TDD, coverage >= 85%, and Gate A/B rules.
  7. Owner decisions `D1` through `D5` documented and required before any install.
  8. Stage 6 install and validation loop locked in `not_started` state behind
     `assert_install_loop_authorized()`.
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
from typing import Any, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from . import auth as _auth
    from .mask import mask as _mask
    from .temporal_memory_audit import iter_jsonl_lines, read_last_nonempty_line

BLUEPRINT_PACK_SCHEMA_VERSION = "rex-stack-blueprint-pack-v1"
GENESIS_HASH = "0" * 64
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_NON_HUMAN_TOKEN_RE = re.compile(
    r"(?:^|[_.\-\s])(?:model|llm|agent|bot|worker|gemini|qwen)(?:$|[_.\-\s])",
    re.IGNORECASE,
)
_MERMAID_BLOCK_RE = re.compile(r"```mermaid\s*\n(.*?)```", re.DOTALL)
_WILDCARD_BIND_LITERAL = "0.0." + "0.0"
_FORBIDDEN_OPEN_PORT_RE = re.compile(
    r"(?:"
    + re.escape(_WILDCARD_BIND_LITERAL)
    + r"|\bufw\s+allow\b|\bfirewall-cmd\s+--add-port\b|\bopen_wan_firewall_ports\s*=\s*true\b)",
    re.IGNORECASE,
)
_PREMATURE_INSTALL_CLAIM_RE = re.compile(
    r"\b(?:install_loop_status:\s*installed_on_host|install_and_validation_loop:\s*started|stage_6_status:\s*running)\b",
    re.IGNORECASE,
)

REQUIRED_ARTIFACTS: tuple[str, ...] = (
    "README.md",
    "OZET.tr.md",
    "templates/init.lua",
    "templates/agy-hooks.json",
    "templates/chief-status-SKILL.md",
    "templates/gate-guard.py",
)

REQUIRED_README_TOKENS: tuple[str, ...] = (
    "ORCH-79",
    "Read-Only Verification",
    "```mermaid",
    "Zero Open Firewall Ports",
    "127.0.0.1",
    "tailscale0",
    "Operational Runbook",
    "Chatlon",
    "Java 25",
    "Spring Boot",
    "PostgreSQL",
    "BIAN",
    "Initiated",
    "Booked",
    "Settled",
    "Reversed",
    "Transactional Outbox",
    "Gate A",
    "Gate B",
    "85%",
    "D1",
    "D2",
    "D3",
    "D4",
    "D5",
    "not_started",
)

REQUIRED_TR_TOKENS: tuple[str, ...] = (
    "ORCH-79",
    "Türkçe Özet",
    "not_started",
    "Chatlon",
    "Java 25",
    "PostgreSQL",
    "BIAN",
    "D1",
    "D2",
    "D3",
    "D4",
    "D5",
)


class RexStackBlueprintError(RuntimeError):
    """Fail-closed domain error raised for blueprint, security, budget, or approval violations."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _require_role(identity: Mapping[str, Any] | None, action: str) -> None:
    role = (identity or {}).get("role")
    if not _auth.can(str(role or ""), action):
        actor = (identity or {}).get("user") or "anonymous"
        raise PermissionError(f"actor={actor!r} role={role!r} denied action={action!r}")


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_canonical(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _validate_safe_id(raw_id: str) -> str:
    val = str(raw_id or "").strip()
    if not _SAFE_ID_RE.match(val):
        raise RexStackBlueprintError("invalid_pack_id", f"unsafe pack_id: {raw_id!r}")
    return val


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
        raise RexStackBlueprintError("io_budget_exceeded", f"rex blueprint I/O budget exceeded: {usage}")
    return usage


def _atomic_write_json(path: pathlib.Path, obj: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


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


def _inspect_blueprint_tree(rb_cfg: Mapping[str, Any]) -> tuple[dict[str, str], int]:
    bp_dir = pathlib.Path(str(rb_cfg["blueprint_dir"]))
    artifact_hashes: dict[str, str] = {}
    contents: dict[str, str] = {}
    reads = 0

    for rel in REQUIRED_ARTIFACTS:
        target = bp_dir / rel
        if not target.is_file():
            raise RexStackBlueprintError("missing_blueprint_artifact", f"missing required blueprint file: {rel}")
        reads += 1
        text = target.read_text(encoding="utf-8")
        if not text.strip():
            raise RexStackBlueprintError("missing_blueprint_artifact", f"empty blueprint file: {rel}")
        contents[rel] = text
        artifact_hashes[rel] = hashlib.sha256(text.encode("utf-8")).hexdigest()

    # Check open firewall ports / wildcard binds in README, Turkish summary, and init.lua / hooks
    for rel in ("README.md", "OZET.tr.md", "templates/init.lua", "templates/agy-hooks.json"):
        hit = _FORBIDDEN_OPEN_PORT_RE.search(contents[rel])
        if hit:
            raise RexStackBlueprintError(
                "open_firewall_or_public_bind_forbidden",
                f"{rel} contains forbidden open-port or wildcard bind token {hit.group(0)!r}",
            )
        premature = _PREMATURE_INSTALL_CLAIM_RE.search(contents[rel])
        if premature:
            raise RexStackBlueprintError(
                "unapproved_install_claim_forbidden",
                f"{rel} claims installation started before owner approval ({premature.group(0)!r})",
            )

    readme = contents["README.md"]
    for tok in REQUIRED_README_TOKENS:
        if tok not in readme:
            raise RexStackBlueprintError(
                "missing_required_blueprint_content",
                f"README.md missing required blueprint token {tok!r}",
            )
    mermaid_blocks = _MERMAID_BLOCK_RE.findall(readme)
    if not mermaid_blocks or "flowchart" not in mermaid_blocks[0]:
        raise RexStackBlueprintError("missing_mermaid_diagram", "README.md must contain a Mermaid flowchart diagram")

    tr_summary = contents["OZET.tr.md"]
    for tok in REQUIRED_TR_TOKENS:
        if tok not in tr_summary:
            raise RexStackBlueprintError(
                "missing_required_blueprint_content",
                f"OZET.tr.md missing required Turkish summary token {tok!r}",
            )

    init_lua = contents["templates/init.lua"]
    for fam in ("chief-plt", "chief-den", "chief-con", "chief-opf", "chief-msf", "chief-lend", "chief-cbdc"):
        if fam not in init_lua:
            raise RexStackBlueprintError("invalid_rex_lua_template", f"init.lua missing session {fam!r}")

    try:
        hooks_obj = json.loads(contents["templates/agy-hooks.json"])
    except json.JSONDecodeError as exc:
        raise RexStackBlueprintError("invalid_hooks_template", f"agy-hooks.json invalid JSON: {exc}") from exc
    hooks_map = hooks_obj.get("hooks") if isinstance(hooks_obj, dict) else None
    if not isinstance(hooks_map, dict) or "PreToolUse" not in hooks_map or "Stop" not in hooks_map:
        raise RexStackBlueprintError("invalid_hooks_template", "agy-hooks.json must define PreToolUse and Stop hooks")

    skill_md = contents["templates/chief-status-SKILL.md"]
    for state_tok in ("working", "blocked", "done", "85%", "BIAN"):
        if state_tok not in skill_md:
            raise RexStackBlueprintError("invalid_status_skill_template", f"chief-status-SKILL.md missing {state_tok!r}")

    guard_py = contents["templates/gate-guard.py"]
    for guard_tok in ("firewall_port_open_forbidden", "wildcard_public_bind_forbidden", "unapproved_host_install_forbidden"):
        if guard_tok not in guard_py:
            raise RexStackBlueprintError("invalid_gate_guard_template", f"gate-guard.py missing {guard_tok!r}")

    return artifact_hashes, reads


def verify_and_store_blueprint_pack(
    rb_cfg: Mapping[str, Any],
    *,
    pack_id: str,
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Read-only verify the Rex + Tailscale + agy blueprint tree and persist a signed pack record."""
    _require_role(actor, "blueprint.rex.verify")
    t0 = time.monotonic()
    safe_id = _validate_safe_id(pack_id)

    artifact_hashes, reads = _inspect_blueprint_tree(rb_cfg)
    writes = 0

    packs_dir = pathlib.Path(str(rb_cfg["packs_dir"]))
    pack_path = packs_dir / f"{safe_id}.json"

    canonical_body = {
        "allow_open_firewall_ports": False,
        "artifact_hashes": artifact_hashes,
        "decisions_verified": list(rb_cfg["decisions_required"]),
        "docs_only": True,
        "install_and_validation_loop_status": "not_started",
        "install_authorized": False,
        "pack_id": safe_id,
        "schema_version": BLUEPRINT_PACK_SCHEMA_VERSION,
        "status": "verified_docs_only_blueprint",
        "validation_slice": {
            "bian_encoded": True,
            "coverage_floor_pct": 85.0,
            "gates": ["Gate A", "Gate B"],
            "name": str(rb_cfg["validation_slice_name"]),
            "stack": str(rb_cfg["validation_stack"]),
            "tdd_red_first": True,
        },
    }
    blueprint_sha = _sha256_canonical(canonical_body)

    if pack_path.is_file():
        reads += 1
        existing = json.loads(pack_path.read_text(encoding="utf-8"))
        if hmac.compare_digest(str(existing.get("blueprint_sha256") or ""), blueprint_sha):
            usage = _enforce_io_budget(
                rb_cfg["io_budget"],
                reads=reads,
                writes=0,
                latency_ms=(time.monotonic() - t0) * 1000.0,
            )
            out = dict(existing)
            out["idempotent_replay"] = True
            out["io_usage"] = usage
            return out
        raise RexStackBlueprintError(
            "pack_id_conflict",
            f"pack_id {safe_id!r} already exists with different blueprint_sha256",
        )

    stored_doc = dict(canonical_body)
    stored_doc["blueprint_sha256"] = blueprint_sha
    _atomic_write_json(pack_path, stored_doc)
    writes += 1

    audit_reads, audit_writes = _append_audit_entry(
        pathlib.Path(str(rb_cfg["audit_log"])),
        payload={
            "actor_role": _mask(str((actor or {}).get("role") or "unknown")),
            "blueprint_sha256": blueprint_sha,
            "decisions_verified": list(rb_cfg["decisions_required"]),
            "event": "rex_stack_blueprint_verified",
            "install_and_validation_loop_status": "not_started",
            "pack_id": safe_id,
            "timestamp_utc": _utc_now_iso(),
        },
    )
    reads += audit_reads
    writes += audit_writes

    usage = _enforce_io_budget(
        rb_cfg["io_budget"],
        reads=reads,
        writes=writes,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    out = dict(stored_doc)
    out["idempotent_replay"] = False
    out["io_usage"] = usage
    return out


def read_blueprint_pack(
    rb_cfg: Mapping[str, Any],
    *,
    pack_id: str,
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Read and integrity-verify a stored Rex stack blueprint verification pack."""
    _require_role(actor, "blueprint.rex.read")
    t0 = time.monotonic()
    safe_id = _validate_safe_id(pack_id)
    pack_path = pathlib.Path(str(rb_cfg["packs_dir"])) / f"{safe_id}.json"
    if not pack_path.is_file():
        raise RexStackBlueprintError("pack_not_found", f"blueprint pack not found: {safe_id}")
    doc = json.loads(pack_path.read_text(encoding="utf-8"))
    actual_sha = str(doc.get("blueprint_sha256") or "")
    body = {k: v for k, v in doc.items() if k != "blueprint_sha256"}
    if not hmac.compare_digest(actual_sha, _sha256_canonical(body)):
        raise RexStackBlueprintError("pack_tampered", f"blueprint pack digest mismatch for {safe_id}")
    usage = _enforce_io_budget(
        rb_cfg["io_budget"],
        reads=1,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    out = dict(doc)
    out["io_usage"] = usage
    return out


def assert_install_loop_authorized(
    rb_cfg: Mapping[str, Any],
    *,
    pack_id: str,
    owner_approval: Mapping[str, Any] | None,
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Fail-closed gate blocking Stage 6 install & Chatlon validation loop until human owner approves D1-D5."""
    _require_role(actor, "blueprint.rex.install_authorize")
    t0 = time.monotonic()

    if rb_cfg.get("allow_install_execution") is not True:
        raise RexStackBlueprintError(
            "install_blocked_pending_owner_approval",
            "nothing may be installed while allow_install_execution is false",
        )

    stored = read_blueprint_pack(rb_cfg, pack_id=pack_id, actor=actor)
    reads = 1

    approval = dict(owner_approval or {})
    approver = str(approval.get("approved_by") or "").strip()
    approver_role = str(approval.get("approved_by_role") or "").strip()
    approver_kind = str(approval.get("approver_kind") or "").strip().lower()
    decision = str(approval.get("decision") or "").strip()
    approved_sha = str(approval.get("blueprint_sha256") or "").strip().lower()
    approved_decisions = approval.get("approved_decisions")
    caller_user = str((actor or {}).get("user") or "").strip()

    if approver_kind != "human" or _NON_HUMAN_TOKEN_RE.search(approver):
        raise RexStackBlueprintError(
            "model_approver_forbidden",
            "owner approval for Rex stack installation must come from a human owner, never a model",
        )
    if not approver or approver == caller_user:
        raise RexStackBlueprintError(
            "self_approval_forbidden",
            "requesting actor cannot self-approve Rex stack installation",
        )
    if approver_role != "owner" or decision != "approve_rex_stack_install_and_validation_loop":
        raise RexStackBlueprintError(
            "invalid_owner_approval",
            "install authorization requires approved_by_role='owner' and decision='approve_rex_stack_install_and_validation_loop'",
        )

    required_keys = list(rb_cfg["decisions_required"])
    if not isinstance(approved_decisions, Mapping) or any(
        not str(approved_decisions.get(k) or "").strip() for k in required_keys
    ):
        raise RexStackBlueprintError(
            "incomplete_owner_decisions",
            f"owner must explicitly approve all decisions {required_keys} before installation",
        )

    if not hmac.compare_digest(approved_sha, str(stored["blueprint_sha256"])):
        raise RexStackBlueprintError(
            "approval_digest_mismatch",
            "owner approval digest does not match stored blueprint_sha256",
        )

    audit_reads, audit_writes = _append_audit_entry(
        pathlib.Path(str(rb_cfg["audit_log"])),
        payload={
            "actor_role": _mask(str((actor or {}).get("role") or "unknown")),
            "approved_by_role": "owner",
            "approved_decision_keys": required_keys,
            "approver_kind": "human",
            "blueprint_sha256": stored["blueprint_sha256"],
            "event": "rex_stack_install_authorized",
            "pack_id": stored["pack_id"],
            "timestamp_utc": _utc_now_iso(),
        },
    )
    reads += audit_reads
    usage = _enforce_io_budget(
        rb_cfg["io_budget"],
        reads=reads,
        writes=audit_writes,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    return {
        "approved_decision_keys": required_keys,
        "blueprint_sha256": stored["blueprint_sha256"],
        "install_authorized": True,
        "io_usage": usage,
        "pack_id": stored["pack_id"],
    }


def verify_audit_chain(rb_cfg: Mapping[str, Any], *, actor: Mapping[str, Any] | None) -> dict[str, Any]:
    """Stream-verify the local Rex stack blueprint audit log hash chain within I/O budget."""
    _require_role(actor, "blueprint.rex.read")
    t0 = time.monotonic()
    audit_path = pathlib.Path(str(rb_cfg["audit_log"]))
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
                raise RexStackBlueprintError(
                    "audit_chain_tampered",
                    f"tampered rex stack blueprint audit log at entry {count + 1}",
                )
            expected_prev = actual_sha
            count += 1
    usage = _enforce_io_budget(
        rb_cfg["io_budget"],
        reads=reads,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    return {"valid": True, "entries": count, "head_sha256": expected_prev, "io_usage": usage}


@activity.defn(name="verify_rex_stack_blueprint_activity")
async def verify_rex_stack_blueprint_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Temporal activity verifying and persisting the docs-only Rex + Tailscale + agy blueprint pack."""
    return verify_and_store_blueprint_pack(
        payload["rb_cfg"],
        pack_id=str(payload["pack_id"]),
        actor=payload.get("actor"),
    )


@workflow.defn(name="RexStackBlueprintWorkflow")
class RexStackBlueprintWorkflow:
    """Deterministic Temporal workflow orchestrating ORCH-79 Rex stack blueprint verification."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            verify_rex_stack_blueprint_activity,
            payload,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )
