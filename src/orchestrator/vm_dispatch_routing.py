"""ORCH-82 (linked to ORCH-81): Routed Linux VM chief order dispatch step.

Trace: ORCH-82 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-82 / UC-PLT-01 / PLT-FS-01 / PLT-F01
Gherkin: features/backlog/orch_82.feature

Connects the Linux VM `agy_dispatch.sh` Temporal dispatch step (`vm_dispatch.dispatch_vm_chief_order`)
to ORCH-81 per-family Temporal namespace routing and 7-segment business-readable workflow IDs:
  1. BA use-case traceability chain -> 7-segment readable workflow ID:
     `/<family>/vm-chief-dispatch/linux-agent-host/mvp-1/agy-order-dispatch/v01/execute-order`
  2. Per-family Temporal namespace resolution (`orch`, `fam-plt`, `fam-den`, ...) with `agentops`
     kept strictly as a read-only archive.
  3. Behind default-off `vm_dispatch.enabled` flag (`False` -> `legacy_dry_run`, zero subprocess).
  4. Executes `/opt/agent-host/bin/agy_dispatch.sh FAM ORDER [CONV]` inside the Linux VM,
     parses result JSON, fails closed on non-zero exit or `status != "ok"`, respects hold/stop
     markers, posts masked Kaneo comments, handles idempotent retries, and persists a
     SHA-256 tamper-evident receipt and hash-chained local audit trail with zero secret leaks.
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
    from .mask import mask as _mask
    from .temporal_memory_audit import iter_jsonl_lines, read_last_nonempty_line

RECEIPT_SCHEMA_VERSION = "vm-dispatch-receipt-v1"
GENESIS_HASH = "0" * 64
_SAFE_RECEIPT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")
_ROUTING_HOOKS: dict[str, Any] = {}

VM_DISPATCH_ROUTING_RETRY = RetryPolicy(
    maximum_attempts=2,
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=10),
    non_retryable_error_types=[
        "VmDispatchRoutingError",
        "NamespaceMigrationError",
        "InvalidFamilyError",
        "HoldBlockedError",
        "PortabilityError",
        "PermissionError",
    ],
)


class VmDispatchRoutingError(RuntimeError):
    """Fail-closed domain error for routed VM dispatch receipts, audit, or I/O budget."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def set_vm_dispatch_routing_hooks(**hooks: Any) -> dict[str, Any]:
    """Install optional runtime/test hooks for Temporal activity execution."""
    for k, v in hooks.items():
        if v is not None:
            _ROUTING_HOOKS[k] = v
    return dict(_ROUTING_HOOKS)


def clear_vm_dispatch_routing_hooks() -> None:
    """Clear registered VM dispatch routing hooks."""
    _ROUTING_HOOKS.clear()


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
        raise VmDispatchRoutingError("io_budget_exceeded", f"vm dispatch routing I/O budget exceeded: {usage}")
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


def build_vm_dispatch_workflow_id(
    vdr_cfg: Mapping[str, Any],
    *,
    family: str,
    activity_slug: str = "execute-order",
) -> str:
    """Build canonical 7-segment business-readable workflow ID for a family VM chief dispatch."""
    return _nm.format_readable_workflow_id(
        family=str(family or "").strip().lower(),
        use_case=str(vdr_cfg["use_case_slug"]),
        feature_set=str(vdr_cfg["feature_set_slug"]),
        mvp=str(vdr_cfg["mvp_slug"]),
        feature=str(vdr_cfg["feature_slug"]),
        version=str(vdr_cfg["version_slug"]),
        activity_slug=activity_slug,
    )


def _make_receipt_id(family: str, attempt_key: str) -> str:
    digest = hashlib.sha256(f"{family}:{attempt_key}".encode("utf-8")).hexdigest()[:20]
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", f"{family.lower()}-{attempt_key}").strip("-")[:40] or "dispatch"
    return f"{safe}-{digest}"


def execute_routed_vm_dispatch(
    cfg: dict[str, Any],
    *,
    family: str,
    order_path: str,
    card_key: str = "",
    attempt_key: str = "",
    conversation_id: str | None = None,
    task_id: str = "",
    workflow_id: str = "",
    verified_namespaces: set[str],
    runner: Callable[..., Any] | None = None,
    kaneo_poster: Callable[..., dict[str, Any]] | None = None,
    actor: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Route a chief order to its ORCH-81 family namespace and execute via Linux VM agy_dispatch.sh."""
    _require_role(actor, "vm.dispatch.execute")
    t0 = time.monotonic()

    vdr_cfg = cfg["vm_dispatch_routing"]
    nm_cfg = cfg["namespace_routing_migration"]
    effective_wf_id = workflow_id or build_vm_dispatch_workflow_id(vdr_cfg, family=family)

    # Link to ORCH-81: enforce business-readable workflow ID, dedicated family namespace, and agentops read-only guard
    routed_ns = _nm.route_new_workflow(
        nm_cfg,
        family=family,
        workflow_id=effective_wf_id,
        verified_namespaces=verified_namespaces,
        actor=actor,
    )
    route_elapsed_ms = (time.monotonic() - t0) * 1000.0

    idem_key = attempt_key or f"{card_key or routed_ns['family']}:{order_path}:1"
    dispatch_out = _vmd.dispatch_vm_chief_order(
        cfg=cfg,
        family=routed_ns["family"],
        order_path=order_path,
        card_key=card_key,
        attempt_key=idem_key,
        conversation_id=conversation_id,
        task_id=task_id,
        runner=runner,
        kaneo_poster=kaneo_poster,
    )

    io_t0 = time.monotonic()
    receipt_id = _make_receipt_id(routed_ns["family"], idem_key)
    receipt_path = pathlib.Path(str(vdr_cfg["receipts_dir"])) / f"{receipt_id}.json"
    reads = 0
    writes = 0

    if dispatch_out.get("idempotent_replay") and receipt_path.is_file():
        reads += 1
        existing_rec = json.loads(receipt_path.read_text(encoding="utf-8"))
        usage = _enforce_io_budget(
            vdr_cfg["io_budget"],
            reads=reads,
            writes=0,
            latency_ms=route_elapsed_ms + (time.monotonic() - io_t0) * 1000.0,
        )
        return {
            **dispatch_out,
            "io_usage": usage,
            "receipt_id": receipt_id,
            "receipt_sha256": existing_rec.get("receipt_sha256", ""),
            "target_namespace": routed_ns["target_namespace"],
            "task_queue": routed_ns["task_queue"],
            "workflow_id": effective_wf_id,
        }

    secret = _vmd.load_vm_secret(str((cfg.get("vm_dispatch") or {}).get("kaneo_secret_file") or ""))

    def _scrub(val: str) -> str:
        cleaned = val.replace(secret, "[REDACTED]") if secret else val
        return _mask(cleaned)

    receipt_body = {
        "archive_namespace_read_only": routed_ns["archive_namespace_read_only"],
        "attempt_key": _scrub(str(idem_key)),
        "card_key": _scrub(str(card_key)),
        "conversation_id": _scrub(str(dispatch_out.get("conversation_id") or "")),
        "family": routed_ns["family"],
        "kaneo_recorded": bool(dispatch_out.get("kaneo_recorded", False)),
        "mode": str(dispatch_out.get("mode") or "vm_dispatch"),
        "order_path": _scrub(str(order_path)),
        "receipt_id": receipt_id,
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "status": str(dispatch_out.get("status") or dispatch_out.get("action") or "unknown"),
        "target_namespace": routed_ns["target_namespace"],
        "task_queue": routed_ns["task_queue"],
        "workflow_id": effective_wf_id,
    }
    receipt_sha = _sha256_canonical(receipt_body)
    stored_receipt = dict(receipt_body)
    stored_receipt["receipt_sha256"] = receipt_sha
    _atomic_write_json(receipt_path, stored_receipt)
    writes += 1

    audit_reads, audit_writes = _append_audit_entry(
        pathlib.Path(str(vdr_cfg["audit_log"])),
        payload={
            "actor_role": _mask(str((actor or {}).get("role") or "unknown")),
            "event": "routed_vm_chief_dispatch_recorded",
            "family": routed_ns["family"],
            "mode": receipt_body["mode"],
            "receipt_id": receipt_id,
            "receipt_sha256": receipt_sha,
            "status": receipt_body["status"],
            "target_namespace": routed_ns["target_namespace"],
            "timestamp_utc": _utc_now_iso(),
            "workflow_id": effective_wf_id,
        },
    )
    reads += audit_reads
    writes += audit_writes

    usage = _enforce_io_budget(
        vdr_cfg["io_budget"],
        reads=reads,
        writes=writes,
        latency_ms=route_elapsed_ms + (time.monotonic() - io_t0) * 1000.0,
    )
    return {
        **dispatch_out,
        "io_usage": usage,
        "receipt_id": receipt_id,
        "receipt_sha256": receipt_sha,
        "target_namespace": routed_ns["target_namespace"],
        "task_queue": routed_ns["task_queue"],
        "workflow_id": effective_wf_id,
    }


def read_dispatch_receipt(
    vdr_cfg: Mapping[str, Any],
    *,
    receipt_id: str,
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Read and integrity-verify a stored VM chief dispatch receipt."""
    _require_role(actor, "vm.dispatch.read")
    t0 = time.monotonic()
    rid = str(receipt_id or "").strip()
    if not _SAFE_RECEIPT_RE.match(rid):
        raise VmDispatchRoutingError("invalid_receipt_id", f"unsafe receipt_id: {receipt_id!r}")
    path = pathlib.Path(str(vdr_cfg["receipts_dir"])) / f"{rid}.json"
    if not path.is_file():
        raise VmDispatchRoutingError("receipt_not_found", f"dispatch receipt not found: {rid}")
    doc = json.loads(path.read_text(encoding="utf-8"))
    actual_sha = str(doc.get("receipt_sha256") or "")
    body = {k: v for k, v in doc.items() if k != "receipt_sha256"}
    if not hmac.compare_digest(actual_sha, _sha256_canonical(body)):
        raise VmDispatchRoutingError("receipt_tampered", f"dispatch receipt digest mismatch for {rid}")
    usage = _enforce_io_budget(
        vdr_cfg["io_budget"],
        reads=1,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    out = dict(doc)
    out["io_usage"] = usage
    return out


def verify_audit_chain(vdr_cfg: Mapping[str, Any], *, actor: Mapping[str, Any] | None) -> dict[str, Any]:
    """Stream-verify the local VM dispatch routing audit log hash chain within I/O budget."""
    _require_role(actor, "vm.dispatch.read")
    t0 = time.monotonic()
    audit_path = pathlib.Path(str(vdr_cfg["audit_log"]))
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
                raise VmDispatchRoutingError(
                    "audit_chain_tampered",
                    f"tampered vm dispatch routing audit log at entry {count + 1}",
                )
            expected_prev = actual_sha
            count += 1
    usage = _enforce_io_budget(
        vdr_cfg["io_budget"],
        reads=reads,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    return {"valid": True, "entries": count, "head_sha256": expected_prev, "io_usage": usage}


@activity.defn(name="execute_routed_vm_dispatch_activity")
def execute_routed_vm_dispatch_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Temporal activity dispatching a chief order on Linux VM agent-host in its ORCH-81 family namespace."""
    runner = _ROUTING_HOOKS.get("runner")
    kaneo_poster = _ROUTING_HOOKS.get("kaneo_poster")
    verified = set(_ROUTING_HOOKS.get("verified_namespaces") or payload.get("verified_namespaces") or ())
    return execute_routed_vm_dispatch(
        payload["cfg"],
        family=str(payload["family"]),
        order_path=str(payload["order_path"]),
        card_key=str(payload.get("card_key") or ""),
        attempt_key=str(payload.get("attempt_key") or ""),
        conversation_id=payload.get("conversation_id"),
        task_id=str(payload.get("task_id") or ""),
        workflow_id=str(payload.get("workflow_id") or ""),
        verified_namespaces=verified,
        runner=runner,
        kaneo_poster=kaneo_poster,
        actor=payload.get("actor"),
    )


@workflow.defn(name="VmChiefOrderDispatchWorkflow")
class VmChiefOrderDispatchWorkflow:
    """Deterministic Temporal workflow orchestrating ORCH-82 Linux VM chief dispatch."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            execute_routed_vm_dispatch_activity,
            payload,
            start_to_close_timeout=timedelta(seconds=900),
            retry_policy=VM_DISPATCH_ROUTING_RETRY,
        )
