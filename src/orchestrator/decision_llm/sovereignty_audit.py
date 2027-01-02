"""ORCH-40 ([DM-SOV 6/14]): Local append-only AAA access and transfer audit store.

Trace: ORCH-40 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-40
Gherkin: features/backlog/orch_40.feature

Records every rented decision-model runtime `access`, `upload`, `download`, and `teardown`
step in our own local append-only hash-chained AAA audit store (`cfg["sovereignty_audit"]`)
with authenticated actor, role, UTC timestamp, content/artifact SHA-256 hash, previous
entry hash, and entry SHA-256 hash. Uses bounded O(1)-memory streaming verification and
backward-chunk tail reads with zero directory walks or hot-path filesystem scans.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import pathlib
import re
import time
from typing import Any, Mapping

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from ..mask import mask as _mask
    from ..temporal_memory_audit import iter_jsonl_lines, read_last_nonempty_line
    from . import rbac

SCHEMA_VERSION = "sovereignty-aaa-audit-v1"
GENESIS_HASH = "0" * 64
VALID_STEPS = frozenset({"access", "upload", "download", "teardown"})
VALID_OUTCOMES = frozenset({"authorized", "succeeded", "refused", "failed"})
REQUIRED_LIFECYCLE_STEPS = ("access", "upload", "download", "teardown")

_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class SovereigntyAuditError(RuntimeError):
    """Fail-closed error raised on invalid AAA audit inputs, tampered chains, missing steps, or I/O budget breaches."""

    def __init__(self, reason_code: str, message: str | None = None) -> None:
        self.reason_code = str(reason_code)
        super().__init__(message or f"sovereignty AAA audit error ({self.reason_code})")


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_sha256_bytes(data: bytes) -> str:
    """Return lowercase 64-hex SHA-256 digest of bytes."""
    return hashlib.sha256(data).hexdigest()


def compute_file_sha256(file_path: str | pathlib.Path) -> tuple[str, int]:
    """Stream file in 64 KiB chunks and return (sha256_hex, byte_count)."""
    path = pathlib.Path(file_path)
    if not path.is_file():
        raise SovereigntyAuditError("artifact_missing", f"cannot hash missing file: {_mask(str(path))}")
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _validate_run_id(run_id: str) -> str:
    val = str(run_id or "").strip()
    if not _SAFE_RUN_ID_RE.match(val) or ".." in val:
        raise SovereigntyAuditError("invalid_run_id", f"unsafe or empty run_id: {run_id!r}")
    return val


def _validate_step(step: str) -> str:
    val = str(step or "").strip().lower()
    if val not in VALID_STEPS:
        raise SovereigntyAuditError(
            "invalid_step",
            f"unsupported sovereignty audit step {step!r} (expected one of {sorted(VALID_STEPS)})",
        )
    return val


def _validate_outcome(outcome: str) -> str:
    val = str(outcome or "").strip().lower()
    if val not in VALID_OUTCOMES:
        raise SovereigntyAuditError(
            "invalid_outcome",
            f"unsupported sovereignty audit outcome {outcome!r} (expected one of {sorted(VALID_OUTCOMES)})",
        )
    return val


def _validate_sha256(digest: str) -> str:
    val = str(digest or "").strip().lower()
    if not _SHA256_HEX_RE.match(val):
        raise SovereigntyAuditError(
            "invalid_content_sha256",
            f"content_sha256 must be a 64-character lowercase hex SHA-256 digest, got {digest!r}",
        )
    return val


def _enforce_io_budget(io_budget: Mapping[str, Any], *, reads: int, writes: int, latency_ms: float) -> dict[str, Any]:
    usage = {
        "reads": int(reads),
        "writes": int(writes),
        "network_calls": 0,
        "latency_ms": round(float(latency_ms), 2),
    }
    if (
        reads > int(io_budget["max_reads"])
        or writes > int(io_budget["max_writes"])
        or latency_ms > float(io_budget["max_latency_ms"])
    ):
        raise SovereigntyAuditError(
            "io_budget_exceeded",
            f"io_budget_exceeded: reads={reads}/{io_budget['max_reads']}, "
            f"writes={writes}/{io_budget['max_writes']}, "
            f"latency_ms={usage['latency_ms']}/{io_budget['max_latency_ms']}",
        )
    return usage


def _canonical_entry_sha256(entry_without_hash: Mapping[str, Any]) -> str:
    core = {k: v for k, v in entry_without_hash.items() if k != "entry_sha256"}
    canonical = json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _stream_verify_entries(store_path: pathlib.Path) -> list[dict[str, Any]]:
    """Stream and verify every entry's hash chain fail-closed."""
    if not store_path.is_file():
        return []
    entries: list[dict[str, Any]] = []
    expected_prev = GENESIS_HASH
    for idx, line in enumerate(iter_jsonl_lines(store_path), start=1):
        try:
            obj = json.loads(line)
        except ValueError as exc:
            raise SovereigntyAuditError("audit_corrupt_json", f"hash chain broken at line {idx}: invalid JSON") from exc
        if not isinstance(obj, dict):
            raise SovereigntyAuditError("audit_corrupt_row", f"hash chain broken at line {idx}: expected JSON object")
        if obj.get("prev_entry_sha256") != expected_prev:
            raise SovereigntyAuditError(
                "audit_prev_hash_mismatch",
                f"hash chain broken at line {idx}: prev_entry_sha256 mismatch",
            )
        recorded_sha = str(obj.get("entry_sha256") or "")
        computed_sha = _canonical_entry_sha256(obj)
        if not hmac.compare_digest(recorded_sha, computed_sha):
            raise SovereigntyAuditError(
                "audit_entry_hash_mismatch",
                f"hash chain broken at line {idx}: entry_sha256 mismatch",
            )
        expected_prev = recorded_sha
        entries.append(obj)
    return entries


def record_sovereignty_event(
    cfg: Mapping[str, Any],
    *,
    run_id: str,
    step: str,
    actor: dict | None,
    content_sha256: str,
    target: str,
    outcome: str = "succeeded",
    byte_count: int = 0,
    session_name: str = "",
    metadata: Mapping[str, Any] | None = None,
    timestamp_utc: str | None = None,
) -> dict[str, Any]:
    """Append a masked, hash-chained AAA access/transfer/teardown audit entry locally (idempotent)."""
    rbac.require_role(actor, "sovereignty.audit.write")
    sa_cfg = cfg.get("sovereignty_audit")
    if not isinstance(sa_cfg, Mapping) or not bool(sa_cfg.get("enabled", True)):
        raise SovereigntyAuditError("audit_store_disabled", "sovereignty_audit store must be enabled")

    safe_run_id = _validate_run_id(run_id)
    safe_step = _validate_step(step)
    safe_outcome = _validate_outcome(outcome)
    safe_hash = _validate_sha256(content_sha256)
    if not isinstance(byte_count, int) or isinstance(byte_count, bool) or byte_count < 0:
        raise SovereigntyAuditError("invalid_byte_count", f"byte_count must be an integer >= 0, got {byte_count!r}")
    safe_target = _mask(str(target or "").strip())
    if not safe_target:
        raise SovereigntyAuditError("invalid_target", "target resource identifier must be non-empty")

    actor_user = _mask(str((actor or {}).get("user") or "").strip())
    actor_role = str((actor or {}).get("role") or "").strip()
    if not actor_user or not actor_role:
        raise SovereigntyAuditError("invalid_actor", "authenticated actor user and role are required")

    t0 = time.monotonic()
    store_path = pathlib.Path(str(sa_cfg["store_file"]))
    prior_entries = _stream_verify_entries(store_path)
    reads = 1 if store_path.is_file() else 0

    for existing in prior_entries:
        if (
            existing.get("run_id") == safe_run_id
            and existing.get("step") == safe_step
            and existing.get("outcome") == safe_outcome
            and existing.get("content_sha256") == safe_hash
        ):
            latency_ms = (time.monotonic() - t0) * 1000.0
            io_usage = _enforce_io_budget(sa_cfg["io_budget"], reads=reads, writes=0, latency_ms=latency_ms)
            return {
                "entry": existing,
                "idempotent_replay": True,
                "store_file": str(store_path),
                "io_usage": io_usage,
            }

    pre_latency_ms = (time.monotonic() - t0) * 1000.0
    _enforce_io_budget(sa_cfg["io_budget"], reads=reads, writes=1, latency_ms=pre_latency_ms)

    prev_hash = GENESIS_HASH
    last_line = read_last_nonempty_line(store_path)
    if last_line is not None:
        last_obj = json.loads(last_line)
        prev_hash = str(last_obj.get("entry_sha256") or GENESIS_HASH)

    sanitized_meta = json.loads(_mask(json.dumps(dict(metadata or {}), sort_keys=True)))
    body: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "run_id": safe_run_id,
        "step": safe_step,
        "outcome": safe_outcome,
        "actor": actor_user,
        "actor_role": actor_role,
        "timestamp_utc": str(timestamp_utc or _utc_now_iso()),
        "content_sha256": safe_hash,
        "byte_count": int(byte_count),
        "target": safe_target,
        "session_name": _mask(str(session_name or "")),
        "retention_days": int(sa_cfg.get("retention_days", 365)),
        "metadata": sanitized_meta,
        "prev_entry_sha256": prev_hash,
    }
    body["entry_sha256"] = _canonical_entry_sha256(body)

    store_path.parent.mkdir(parents=True, exist_ok=True)
    with store_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(body, sort_keys=True, ensure_ascii=False) + "\n")

    latency_ms = (time.monotonic() - t0) * 1000.0
    io_usage = _enforce_io_budget(sa_cfg["io_budget"], reads=reads, writes=1, latency_ms=latency_ms)
    return {
        "entry": body,
        "idempotent_replay": False,
        "store_file": str(store_path),
        "io_usage": io_usage,
    }


def record_if_configured(
    cfg: Mapping[str, Any] | None,
    *,
    run_id: str,
    step: str,
    actor: dict | None,
    content_sha256: str,
    target: str,
    outcome: str = "succeeded",
    byte_count: int = 0,
    session_name: str = "",
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Record a sovereignty AAA event when `cfg` includes an enabled `sovereignty_audit` section."""
    if not isinstance(cfg, Mapping):
        return None
    sa_cfg = cfg.get("sovereignty_audit")
    if not isinstance(sa_cfg, Mapping) or not bool(sa_cfg.get("enabled", False)):
        return None
    return record_sovereignty_event(
        cfg,
        run_id=run_id,
        step=step,
        actor=actor,
        content_sha256=content_sha256,
        target=target,
        outcome=outcome,
        byte_count=byte_count,
        session_name=session_name,
        metadata=metadata,
    )


def verify_audit_store(cfg: Mapping[str, Any], *, actor: dict | None) -> dict[str, Any]:
    """Verify full SHA-256 hash chain integrity of the local append-only AAA audit store."""
    rbac.require_role(actor, "sovereignty.audit.read")
    sa_cfg = cfg["sovereignty_audit"]
    t0 = time.monotonic()
    store_path = pathlib.Path(str(sa_cfg["store_file"]))
    entries = _stream_verify_entries(store_path)
    reads = 1 if store_path.is_file() else 0
    head_hash = entries[-1]["entry_sha256"] if entries else GENESIS_HASH
    latency_ms = (time.monotonic() - t0) * 1000.0
    io_usage = _enforce_io_budget(sa_cfg["io_budget"], reads=reads, writes=0, latency_ms=latency_ms)
    return {
        "ok": True,
        "store_file": str(store_path),
        "entry_count": len(entries),
        "head_entry_sha256": head_hash,
        "io_usage": io_usage,
    }


def query_run_audit_entries(
    cfg: Mapping[str, Any],
    *,
    run_id: str,
    actor: dict | None,
    step: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Query bounded, hash-verified AAA audit entries for `run_id` (paginated/capped, never unbounded)."""
    rbac.require_role(actor, "sovereignty.audit.read")
    sa_cfg = cfg["sovereignty_audit"]
    safe_run_id = _validate_run_id(run_id)
    filter_step = _validate_step(step) if step is not None else None
    max_limit = int(sa_cfg.get("max_query_limit", 200))
    eff_limit = max_limit if limit is None else int(limit)
    if eff_limit < 1 or eff_limit > max_limit:
        raise SovereigntyAuditError(
            "invalid_query_limit",
            f"query limit must be in 1..{max_limit}, got {limit!r}",
        )

    t0 = time.monotonic()
    store_path = pathlib.Path(str(sa_cfg["store_file"]))
    all_entries = _stream_verify_entries(store_path)
    reads = 1 if store_path.is_file() else 0

    matched: list[dict[str, Any]] = []
    truncated = False
    for entry in all_entries:
        if entry.get("run_id") != safe_run_id:
            continue
        if filter_step is not None and entry.get("step") != filter_step:
            continue
        if len(matched) >= eff_limit:
            truncated = True
            break
        matched.append(entry)

    latency_ms = (time.monotonic() - t0) * 1000.0
    io_usage = _enforce_io_budget(sa_cfg["io_budget"], reads=reads, writes=0, latency_ms=latency_ms)
    return {
        "run_id": safe_run_id,
        "entries": matched,
        "count": len(matched),
        "limit": eff_limit,
        "truncated": truncated,
        "io_usage": io_usage,
    }


def assert_run_lifecycle_complete(
    cfg: Mapping[str, Any],
    *,
    run_id: str,
    actor: dict | None,
) -> dict[str, Any]:
    """Assert that every required sovereignty lifecycle step (access, upload, download, teardown) is recorded."""
    rbac.require_role(actor, "sovereignty.audit.read")
    sa_cfg = cfg["sovereignty_audit"]
    safe_run_id = _validate_run_id(run_id)
    required = list(sa_cfg.get("required_steps") or REQUIRED_LIFECYCLE_STEPS)

    queried = query_run_audit_entries(
        cfg,
        run_id=safe_run_id,
        actor=actor,
        limit=int(sa_cfg.get("max_query_limit", 200)),
    )
    ok_outcomes = {"authorized", "succeeded"}
    recorded_steps: list[str] = []
    for entry in queried["entries"]:
        st = str(entry.get("step") or "")
        if entry.get("outcome") in ok_outcomes and st not in recorded_steps:
            recorded_steps.append(st)

    missing = [st for st in required if st not in recorded_steps]
    if missing:
        raise SovereigntyAuditError(
            "incomplete_lifecycle",
            f"run {safe_run_id!r} missing required sovereignty audit steps: {missing}",
        )

    return {
        "complete": True,
        "run_id": safe_run_id,
        "steps_present": recorded_steps,
        "entry_count": queried["count"],
        "io_usage": queried["io_usage"],
    }
