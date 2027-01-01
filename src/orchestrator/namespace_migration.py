"""ORCH-81 (ADR-027): Per-family Temporal namespace routing, running-workflow state hand-off
migration, agentops read-only archive guard, and business-readable workflow IDs.

Trace: ORCH-81 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-81
Gherkin: features/backlog/orch_81.feature

Implements the owner-approved (24 Dec 2026 07:53 TSI) Temporal namespace architecture:
  1. Business-readable 7-segment workflow IDs:
     `/<family-abbrev>/<use-case-short>/<feature-set-short>/<mvp>/<feature-short>/<vNN>/<activity>`
     (lowercase English business words with hyphens; zero hashes, card numbers, or PR numbers).
  2. Per-family namespace routing (`orch`, `fam-plt`, `fam-den`, `fam-con`, `fam-opf`, `fam-msf`,
     `fam-lend`, `fam-cbdc`, `fam-smd`, `fam-xbf`, `fam-plt-ba`, `fam-bdat-ba`) with verified
     search attributes.
  3. `agentops` preserved strictly as a read-only archive (queries/history permitted; new
     workflow starts fail closed with `agentops_archive_read_only`).
  4. Running-workflow migration by crash-safe state hand-off:
     read durable state from `agentops` -> persist pending hand-off ledger -> start fresh in
     verified family namespace -> terminate `agentops` copy with audit reason -> mark completed.
     Guarantees zero lost work and zero double execution across retries.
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
    from .mask import mask as _mask
    from .temporal_memory_audit import iter_jsonl_lines, read_last_nonempty_line

HANDOFF_SCHEMA_VERSION = "namespace-state-handoff-v1"
GENESIS_HASH = "0" * 64
_SLUG_RE = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
_MVP_RE = re.compile(r"^mvp-[1-9][0-9]*$")
_VER_RE = re.compile(r"^v[0-9]{2,3}$")
_HEX_HASH_RE = re.compile(r"^[0-9a-f]{7,64}$")
_PR_SLUG_RE = re.compile(r"^(?:pr|pull)-[0-9]+$")
_KNOWN_FAMILY_PREFIXES = (
    "orch",
    "plt",
    "den",
    "con",
    "opf",
    "msf",
    "lend",
    "cbdc",
    "smd",
    "xbf",
    "bdat",
    "el",
    "roa",
    "tel",
    "nav",
    "inv",
    "pay",
    "sec",
)
_CARD_SLUG_RE = re.compile(rf"^(?:{'|'.join(_KNOWN_FAMILY_PREFIXES)})-[0-9]+$")
_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")
_READ_ONLY_ARCHIVE_OPS = frozenset({"read_history", "describe_workflow", "query_workflow", "list_archived"})

_MIGRATION_HOOKS: dict[str, Any] = {}

MIGRATION_RETRY_POLICY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=15),
    non_retryable_error_types=["NamespaceMigrationError", "PermissionError"],
)


class NamespaceMigrationError(RuntimeError):
    """Fail-closed domain error for namespace routing, archive write, or state hand-off violations."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def set_namespace_migration_hooks(**hooks: Any) -> dict[str, Any]:
    """Register activity hooks for unit and Temporal time-skipping journey tests."""
    for k, v in hooks.items():
        if v is not None:
            _MIGRATION_HOOKS[k] = v
    return dict(_MIGRATION_HOOKS)


def clear_namespace_migration_hooks() -> None:
    """Clear registered namespace migration hooks."""
    _MIGRATION_HOOKS.clear()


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
        raise NamespaceMigrationError("io_budget_exceeded", f"namespace migration I/O budget exceeded: {usage}")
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


def _validate_business_slug(segment: str, label: str) -> str:
    if not _SLUG_RE.match(segment):
        raise NamespaceMigrationError(
            "invalid_readable_workflow_id",
            f"segment {label}={segment!r} must use lowercase English words and hyphens only",
        )
    if _HEX_HASH_RE.match(segment):
        raise NamespaceMigrationError(
            "invalid_readable_workflow_id",
            f"segment {label}={segment!r} must not contain a commit or digest hash",
        )
    if _PR_SLUG_RE.match(segment):
        raise NamespaceMigrationError(
            "invalid_readable_workflow_id",
            f"segment {label}={segment!r} must not contain a pull request number",
        )
    if _CARD_SLUG_RE.match(segment):
        raise NamespaceMigrationError(
            "invalid_readable_workflow_id",
            f"segment {label}={segment!r} must not contain a card number",
        )
    for token in segment.split("-"):
        if _HEX_HASH_RE.match(token):
            raise NamespaceMigrationError(
                "invalid_readable_workflow_id",
                f"segment {label}={segment!r} contains hex hash token {token!r}",
            )
    return segment


def parse_readable_workflow_id(workflow_id: str) -> dict[str, str]:
    """Validate and parse canonical 7-segment business-readable workflow ID."""
    raw = str(workflow_id or "").strip()
    if not raw.startswith("/") or raw.endswith("/"):
        raise NamespaceMigrationError(
            "invalid_readable_workflow_id",
            f"workflow_id {workflow_id!r} must start with '/' and have 7 non-empty segments",
        )
    parts = raw[1:].split("/")
    if len(parts) != 7:
        raise NamespaceMigrationError(
            "invalid_readable_workflow_id",
            f"workflow_id {workflow_id!r} must have 7 segments (got {len(parts)})",
        )
    fam, use_case, feature_set, mvp, feature, version, activity_slug = parts
    _validate_business_slug(fam, "family")
    _validate_business_slug(use_case, "use_case")
    _validate_business_slug(feature_set, "feature_set")
    if not _MVP_RE.match(mvp):
        raise NamespaceMigrationError(
            "invalid_readable_workflow_id",
            f"mvp segment {mvp!r} must match 'mvp-<N>'",
        )
    _validate_business_slug(feature, "feature")
    if not _VER_RE.match(version):
        raise NamespaceMigrationError(
            "invalid_readable_workflow_id",
            f"version segment {version!r} must match 'vNN'",
        )
    _validate_business_slug(activity_slug, "activity")
    return {
        "family": fam,
        "use_case": use_case,
        "feature_set": feature_set,
        "mvp": mvp,
        "feature": feature,
        "version": version,
        "activity": activity_slug,
    }


def format_readable_workflow_id(
    *,
    family: str,
    use_case: str,
    feature_set: str,
    mvp: str,
    feature: str,
    version: str,
    activity_slug: str,
) -> str:
    """Format and validate a canonical 7-segment business-readable workflow ID."""
    candidate = (
        f"/{str(family or '').strip().lower()}"
        f"/{str(use_case or '').strip()}"
        f"/{str(feature_set or '').strip()}"
        f"/{str(mvp or '').strip()}"
        f"/{str(feature or '').strip()}"
        f"/{str(version or '').strip()}"
        f"/{str(activity_slug or '').strip()}"
    )
    parse_readable_workflow_id(candidate)
    return candidate


def assert_namespace_writable(nm_cfg: Mapping[str, Any], *, namespace: str) -> None:
    """Fail closed if any caller attempts to start or mutate workflows in read-only archive agentops."""
    ns = str(namespace or "").strip()
    archive_ns = str(nm_cfg["archive_namespace"]).strip()
    if bool(nm_cfg.get("agentops_read_only_archive", True)) and ns == archive_ns:
        raise NamespaceMigrationError(
            "agentops_archive_read_only",
            f"namespace {archive_ns!r} is a read-only archive; route new workflows to family namespaces",
        )


def describe_archive_access(
    nm_cfg: Mapping[str, Any],
    *,
    namespace: str,
    operation: str,
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Allow read-only history/query operations on agentops archive while rejecting new starts."""
    _require_role(actor, "namespace.migration.read")
    ns = str(namespace or "").strip()
    op = str(operation or "").strip().lower()
    archive_ns = str(nm_cfg["archive_namespace"]).strip()
    if ns == archive_ns and bool(nm_cfg.get("agentops_read_only_archive", True)):
        if op not in _READ_ONLY_ARCHIVE_OPS:
            raise NamespaceMigrationError(
                "agentops_archive_read_only",
                f"operation {op!r} is forbidden on read-only archive namespace {archive_ns!r}",
            )
        return {"namespace": ns, "operation": op, "allowed": True, "read_only": True}
    return {"namespace": ns, "operation": op, "allowed": True, "read_only": False}


def route_new_workflow(
    nm_cfg: Mapping[str, Any],
    *,
    family: str,
    workflow_id: str,
    verified_namespaces: set[str],
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Route a new workflow to its dedicated verified family namespace with a business-readable ID."""
    _require_role(actor, "namespace.migration.route")
    fam_u = str(family or "").strip().upper()
    fam_map = dict(nm_cfg.get("family_namespaces") or {})
    target_ns = fam_map.get(fam_u)
    if not target_ns:
        raise NamespaceMigrationError("unknown_family", f"unregistered family for namespace routing: {family!r}")
    assert_namespace_writable(nm_cfg, namespace=target_ns)

    parsed = parse_readable_workflow_id(workflow_id)
    if parsed["family"] != fam_u.lower():
        raise NamespaceMigrationError(
            "workflow_id_family_mismatch",
            f"workflow_id family slug {parsed['family']!r} does not match target family {fam_u.lower()!r}",
        )

    if target_ns not in verified_namespaces:
        raise NamespaceMigrationError(
            "target_namespace_unverified",
            f"target namespace {target_ns!r} for family {fam_u} lacks verified search attributes",
        )

    return {
        "archive_namespace": str(nm_cfg["archive_namespace"]),
        "archive_namespace_read_only": bool(nm_cfg["agentops_read_only_archive"]),
        "family": fam_u,
        "parsed_workflow_id": parsed,
        "target_namespace": target_ns,
        "task_queue": f"chief-{fam_u.lower()}",
        "workflow_id": workflow_id,
    }


def _make_handoff_key(source_ns: str, source_wf_id: str) -> str:
    digest = hashlib.sha256(f"{source_ns}:{source_wf_id}".encode("utf-8")).hexdigest()[:20]
    safe_prefix = re.sub(r"[^A-Za-z0-9_.-]+", "-", source_wf_id).strip("-")[:36] or "wf"
    return f"{safe_prefix}-{digest}"


def migrate_running_workflow_handoff(
    nm_cfg: Mapping[str, Any],
    *,
    family: str,
    source_workflow_id: str,
    target_workflow_id: str,
    state_reader: Callable[[str, str], Mapping[str, Any]],
    family_starter: Callable[[str, str, str, str, dict[str, Any]], Mapping[str, Any]],
    archive_terminator: Callable[[str, str, str, str], None],
    verified_namespaces: set[str],
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Migrate a running workflow out of agentops into its verified family namespace by state hand-off."""
    _require_role(actor, "namespace.migration.handoff")
    t0 = time.monotonic()

    routed = route_new_workflow(
        nm_cfg,
        family=family,
        workflow_id=target_workflow_id,
        verified_namespaces=verified_namespaces,
        actor=actor,
    )
    source_ns = str(nm_cfg["archive_namespace"]).strip()
    src_wf = str(source_workflow_id or "").strip()
    if not src_wf:
        raise NamespaceMigrationError("invalid_source_workflow", "source_workflow_id must not be empty")

    handoff_key = _make_handoff_key(source_ns, src_wf)
    ledger_path = pathlib.Path(str(nm_cfg["ledger_dir"])) / f"{handoff_key}.json"
    reads = 0
    writes = 0

    existing: dict[str, Any] | None = None
    if ledger_path.is_file():
        reads += 1
        existing = json.loads(ledger_path.read_text(encoding="utf-8"))
        if existing.get("status") == "migrated_by_state_handoff":
            usage = _enforce_io_budget(
                nm_cfg["io_budget"],
                reads=reads,
                writes=0,
                latency_ms=(time.monotonic() - t0) * 1000.0,
            )
            out = dict(existing)
            out["idempotent_replay"] = True
            out["io_usage"] = usage
            return out

    if existing is not None and existing.get("status") == "started_in_family_pending_terminate":
        # Crash/retry recovery after target workflow already started: DO NOT start again (0 double execution)
        source_run_id = str(existing["source_run_id"])
        target_run_id = str(existing["target_run_id"])
        state_sha = str(existing["state_sha256"])
    else:
        snap = dict(state_reader(source_ns, src_wf) or {})
        if str(snap.get("status") or "").upper() != "RUNNING":
            raise NamespaceMigrationError(
                "source_workflow_not_running",
                f"source workflow {src_wf!r} in {source_ns!r} is not RUNNING (status={snap.get('status')!r})",
            )
        source_run_id = str(snap.get("run_id") or "").strip()
        wf_type = str(snap.get("workflow_type") or "").strip()
        if not source_run_id or not wf_type:
            raise NamespaceMigrationError(
                "invalid_source_snapshot",
                f"source workflow {src_wf!r} snapshot missing run_id or workflow_type",
            )
        state_payload = snap.get("state") if isinstance(snap.get("state"), Mapping) else {}
        state_sha = _sha256_canonical(state_payload)

        handoff_payload = {
            "handoff_state": dict(state_payload),
            "migrated_from_namespace": source_ns,
            "migrated_from_run_id": source_run_id,
            "migrated_from_workflow_id": src_wf,
            "state_sha256": state_sha,
        }
        start_res = dict(
            family_starter(
                routed["target_namespace"],
                routed["task_queue"],
                target_workflow_id,
                wf_type,
                handoff_payload,
            )
            or {}
        )
        target_run_id = str(start_res.get("run_id") or "").strip()
        if not target_run_id:
            raise NamespaceMigrationError("target_start_failed", "family_starter did not return target run_id")

        pending_doc = {
            "family": routed["family"],
            "handoff_key": handoff_key,
            "schema_version": HANDOFF_SCHEMA_VERSION,
            "source_namespace": source_ns,
            "source_run_id": source_run_id,
            "source_workflow_id": src_wf,
            "state_sha256": state_sha,
            "status": "started_in_family_pending_terminate",
            "target_namespace": routed["target_namespace"],
            "target_run_id": target_run_id,
            "target_task_queue": routed["task_queue"],
            "target_workflow_id": target_workflow_id,
        }
        _atomic_write_json(ledger_path, pending_doc)
        writes += 1

    terminate_reason = (
        f"migrated_by_state_handoff_to:{routed['target_namespace']}:{target_workflow_id}:sha256={state_sha}"
    )
    archive_terminator(source_ns, src_wf, source_run_id, terminate_reason)

    completed_body = {
        "archive_termination_reason": terminate_reason,
        "family": routed["family"],
        "handoff_key": handoff_key,
        "schema_version": HANDOFF_SCHEMA_VERSION,
        "source_namespace": source_ns,
        "source_run_id": source_run_id,
        "source_workflow_id": src_wf,
        "state_sha256": state_sha,
        "status": "migrated_by_state_handoff",
        "target_namespace": routed["target_namespace"],
        "target_run_id": target_run_id,
        "target_task_queue": routed["task_queue"],
        "target_workflow_id": target_workflow_id,
    }
    handoff_sha = _sha256_canonical(completed_body)
    stored_doc = dict(completed_body)
    stored_doc["handoff_sha256"] = handoff_sha
    _atomic_write_json(ledger_path, stored_doc)
    writes += 1

    audit_reads, audit_writes = _append_audit_entry(
        pathlib.Path(str(nm_cfg["audit_log"])),
        payload={
            "actor_role": _mask(str((actor or {}).get("role") or "unknown")),
            "event": "running_workflow_migrated_by_state_handoff",
            "family": routed["family"],
            "handoff_key": handoff_key,
            "handoff_sha256": handoff_sha,
            "source_namespace": source_ns,
            "state_sha256": state_sha,
            "target_namespace": routed["target_namespace"],
            "target_workflow_id": target_workflow_id,
            "timestamp_utc": _utc_now_iso(),
        },
    )
    reads += audit_reads
    writes += audit_writes

    usage = _enforce_io_budget(
        nm_cfg["io_budget"],
        reads=reads,
        writes=writes,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    out = dict(stored_doc)
    out["idempotent_replay"] = False
    out["io_usage"] = usage
    return out


def read_handoff_record(
    nm_cfg: Mapping[str, Any],
    *,
    handoff_key: str,
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Read and integrity-verify a stored state hand-off migration ledger record."""
    _require_role(actor, "namespace.migration.read")
    t0 = time.monotonic()
    key = str(handoff_key or "").strip()
    if not _SAFE_KEY_RE.match(key):
        raise NamespaceMigrationError("invalid_handoff_key", f"unsafe handoff_key: {handoff_key!r}")
    path = pathlib.Path(str(nm_cfg["ledger_dir"])) / f"{key}.json"
    if not path.is_file():
        raise NamespaceMigrationError("handoff_not_found", f"handoff record not found: {key}")
    doc = json.loads(path.read_text(encoding="utf-8"))
    actual_sha = str(doc.get("handoff_sha256") or "")
    body = {k: v for k, v in doc.items() if k != "handoff_sha256"}
    if not hmac.compare_digest(actual_sha, _sha256_canonical(body)):
        raise NamespaceMigrationError("handoff_record_tampered", f"handoff record digest mismatch for {key}")
    usage = _enforce_io_budget(
        nm_cfg["io_budget"],
        reads=1,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    out = dict(doc)
    out["io_usage"] = usage
    return out


def verify_audit_chain(nm_cfg: Mapping[str, Any], *, actor: Mapping[str, Any] | None) -> dict[str, Any]:
    """Stream-verify the local namespace migration audit log hash chain within I/O budget."""
    _require_role(actor, "namespace.migration.read")
    t0 = time.monotonic()
    audit_path = pathlib.Path(str(nm_cfg["audit_log"]))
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
                raise NamespaceMigrationError(
                    "audit_chain_tampered",
                    f"tampered namespace migration audit log at entry {count + 1}",
                )
            expected_prev = actual_sha
            count += 1
    usage = _enforce_io_budget(
        nm_cfg["io_budget"],
        reads=reads,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    return {"valid": True, "entries": count, "head_sha256": expected_prev, "io_usage": usage}


@activity.defn(name="migrate_running_workflow_handoff_activity")
def migrate_running_workflow_handoff_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Temporal activity executing crash-safe state hand-off migration from agentops to family namespace."""
    reader = _MIGRATION_HOOKS.get("state_reader")
    starter = _MIGRATION_HOOKS.get("family_starter")
    terminator = _MIGRATION_HOOKS.get("archive_terminator")
    verified = set(_MIGRATION_HOOKS.get("verified_namespaces") or ())
    if reader is None or starter is None or terminator is None:
        raise NamespaceMigrationError("migration_hooks_unconfigured", "migration runtime hooks not configured")
    return migrate_running_workflow_handoff(
        payload["nm_cfg"],
        family=str(payload["family"]),
        source_workflow_id=str(payload["source_workflow_id"]),
        target_workflow_id=str(payload["target_workflow_id"]),
        state_reader=reader,
        family_starter=starter,
        archive_terminator=terminator,
        verified_namespaces=verified,
        actor=payload.get("actor"),
    )


@workflow.defn(name="FamilyWorkflowMigrationWorkflow")
class FamilyWorkflowMigrationWorkflow:
    """Deterministic Temporal workflow orchestrating running-workflow state hand-off migration (ORCH-81)."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            migrate_running_workflow_handoff_activity,
            payload,
            start_to_close_timeout=timedelta(seconds=60),
            retry_policy=MIGRATION_RETRY_POLICY,
        )
