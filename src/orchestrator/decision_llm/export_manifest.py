"""ORCH-36 ([DM-SOV 2/14]): Four-eyes approval + signed, hashed export manifest gate.

Trace: ORCH-36 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-36
Gherkin: features/backlog/orch_36.feature

Every export upload requires an HMAC-SHA256-signed manifest listing every exported
file and its SHA-256 digest, approved by the accountable lead owner (with optional
distinct second lead co-approver for four-eyes enforcement). All approvals,
authorizations, and refusals are recorded in an append-only hash-chained audit log.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
import pathlib
import time
from typing import Any, Mapping

from ..mask import mask as _mask
from . import anonymizer, rbac, sovereignty_audit

SCHEMA_VERSION = "signed-export-manifest-v1"
GENESIS_HASH = "0" * 64
MIN_SIGNING_KEY_BYTES = 16


class ExportManifestError(RuntimeError):
    """Base error for export manifest governance violations."""


class ExportUploadRefusedError(ExportManifestError):
    """Raised fail-closed whenever an export bundle fails manifest, approval, tamper, or budget checks."""

    def __init__(self, reason_code: str, message: str | None = None) -> None:
        self.reason_code = str(reason_code)
        super().__init__(message or f"export upload refused ({self.reason_code})")


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_signing_key(signing_key: bytes) -> bytes:
    if not isinstance(signing_key, (bytes, bytearray)) or len(signing_key) < MIN_SIGNING_KEY_BYTES:
        raise ValueError(f"signing_key must be at least {MIN_SIGNING_KEY_BYTES} bytes")
    return bytes(signing_key)


def _atomic_write(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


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
        raise ExportUploadRefusedError(
            "io_budget_exceeded",
            f"export manifest I/O budget exceeded (reads={reads}/{io_budget['max_reads']}, "
            f"writes={writes}/{io_budget['max_writes']}, latency_ms={usage['latency_ms']}/{io_budget['max_latency_ms']})",
        )
    return usage


def canonical_manifest_bytes(manifest: Mapping[str, Any]) -> bytes:
    """Serialize manifest deterministically excluding computed signature and manifest_sha256 fields."""
    core = {k: v for k, v in manifest.items() if k not in ("signature", "manifest_sha256")}
    return json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _append_audit_event(audit_path: str | pathlib.Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    path = pathlib.Path(audit_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    prev_hash = GENESIS_HASH
    if path.is_file():
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if lines:
            last_obj = json.loads(lines[-1])
            prev_hash = str(last_obj.get("entry_sha256") or GENESIS_HASH)

    body = {k: v for k, v in payload.items() if k != "entry_sha256"}
    body["prev_entry_sha256"] = prev_hash
    body.setdefault("timestamp_utc", _utc_now_iso())
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    body["entry_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    with path.open("a", encoding="utf-8") as fh:
        fh.write(_mask(json.dumps(body, sort_keys=True)) + "\n")
    return body


def read_and_verify_audit_chain(audit_path: str | pathlib.Path) -> list[dict[str, Any]]:
    """Read and verify the hash-chained export manifest audit log fail-closed."""
    path = pathlib.Path(audit_path)
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    expected_prev = GENESIS_HASH
    for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        obj = json.loads(line)
        if obj.get("prev_entry_sha256") != expected_prev:
            raise ExportManifestError(f"audit chain broken at line {idx}: prev_entry_sha256 mismatch")
        recorded_sha = str(obj.get("entry_sha256") or "")
        core = {k: v for k, v in obj.items() if k != "entry_sha256"}
        computed_sha = hashlib.sha256(
            json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        if not hmac.compare_digest(recorded_sha, computed_sha):
            raise ExportManifestError(f"audit chain broken at line {idx}: entry_sha256 mismatch")
        expected_prev = recorded_sha
        events.append(obj)
    return events


def _collect_export_files(export_root: pathlib.Path, *, manifest_filename: str) -> tuple[list[dict[str, Any]], list[str], int]:
    if not export_root.is_dir():
        raise ExportUploadRefusedError("export_dir_missing", "export directory does not exist")
    rel_paths: list[str] = []
    for p in sorted(export_root.rglob("*")):
        if not p.is_file():
            continue
        if p.name == manifest_filename or p.name.endswith(".tmp"):
            continue
        rel_paths.append(p.relative_to(export_root).as_posix())

    kept, excluded = anonymizer.filter_non_secret_paths(rel_paths)
    reads = 0
    files_meta: list[dict[str, Any]] = []
    for rel in sorted(kept):
        fp = export_root / rel
        data = fp.read_bytes()
        reads += 1
        files_meta.append(
            {
                "path": rel,
                "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    return files_meta, excluded, reads


def build_export_manifest(
    cfg: Mapping[str, Any],
    *,
    export_dir: str | pathlib.Path,
    actor: dict | None,
    export_id: str | None = None,
) -> dict[str, Any]:
    """Build an unsigned SHA-256 file manifest for an export directory (rejecting secret files and empty bundles)."""
    rbac.require_role(actor, "export.manifest")
    t0 = time.monotonic()
    em_cfg = cfg["export_manifest"]
    root = pathlib.Path(export_dir)
    files_meta, excluded, reads = _collect_export_files(root, manifest_filename=str(em_cfg["manifest_filename"]))
    if excluded:
        raise ExportUploadRefusedError("secret_file_in_export", "secret or unsafe file detected in export bundle")
    if not files_meta:
        raise ExportUploadRefusedError("empty_export_bundle", "export bundle contains zero files")

    latency_ms = (time.monotonic() - t0) * 1000.0
    _enforce_io_budget(em_cfg["io_budget"], reads=reads, writes=0, latency_ms=latency_ms)

    bundle_digest = hashlib.sha256(
        "\n".join(f"{f['sha256']}  {f['path']}" for f in files_meta).encode("utf-8")
    ).hexdigest()
    resolved_id = str(export_id or f"exp-{bundle_digest[:12]}")
    return {
        "schema": SCHEMA_VERSION,
        "export_id": resolved_id,
        "key_version": str(em_cfg["key_version"]),
        "created_by": str((actor or {}).get("user") or "unknown"),
        "created_at": _utc_now_iso(),
        "file_count": len(files_meta),
        "bundle_sha256": bundle_digest,
        "files": files_meta,
    }


def approve_and_sign_manifest(
    cfg: Mapping[str, Any],
    *,
    manifest: Mapping[str, Any],
    owner_actor: dict | None,
    signing_key: bytes,
    second_approver_actor: dict | None = None,
    export_dir: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Approve (accountable lead + optional distinct second lead) and HMAC-SHA256 sign an export manifest."""
    rbac.require_role(owner_actor, "export.approve")
    key_bytes = _validate_signing_key(signing_key)
    t0 = time.monotonic()
    em_cfg = cfg["export_manifest"]

    owner_user = str((owner_actor or {}).get("user") or "").strip()
    if not owner_user:
        raise ExportUploadRefusedError("owner_approval_missing", "accountable owner user identity required")

    require_second = bool(em_cfg.get("require_second_approver", False))
    if require_second and second_approver_actor is None:
        raise ExportUploadRefusedError("second_approver_missing", "four-eyes second approver is required")

    approvals: list[dict[str, Any]] = [
        {
            "actor": owner_user,
            "role": str((owner_actor or {}).get("role") or ""),
            "kind": "accountable_owner",
            "approved_at": _utc_now_iso(),
        }
    ]
    if second_approver_actor is not None:
        rbac.require_role(second_approver_actor, "export.approve")
        second_user = str(second_approver_actor.get("user") or "").strip()
        if not second_user:
            raise ExportUploadRefusedError("second_approver_missing", "second approver user identity required")
        if second_user == owner_user:
            raise ExportUploadRefusedError("four_eyes_same_actor", "second approver must be distinct from owner")
        approvals.append(
            {
                "actor": second_user,
                "role": str(second_approver_actor.get("role") or ""),
                "kind": "second_approver",
                "approved_at": _utc_now_iso(),
            }
        )

    files = list(manifest.get("files") or [])
    if not files:
        raise ExportUploadRefusedError("empty_export_bundle", "cannot sign empty export manifest")

    signed: dict[str, Any] = {
        "schema": str(manifest.get("schema") or SCHEMA_VERSION),
        "export_id": str(manifest.get("export_id") or ""),
        "key_version": str(em_cfg["key_version"]),
        "created_by": str(manifest.get("created_by") or owner_user),
        "created_at": str(manifest.get("created_at") or _utc_now_iso()),
        "file_count": len(files),
        "bundle_sha256": str(manifest.get("bundle_sha256") or ""),
        "files": files,
        "approvals": approvals,
        "four_eyes": len(approvals) >= 2,
    }
    canon = canonical_manifest_bytes(signed)
    signed["manifest_sha256"] = hashlib.sha256(canon).hexdigest()
    signed["signature"] = hmac.new(key_bytes, canon, hashlib.sha256).hexdigest()

    writes = 0
    if export_dir is not None:
        out_path = pathlib.Path(export_dir) / str(em_cfg["manifest_filename"])
        _atomic_write(out_path, json.dumps(signed, indent=2, sort_keys=True) + "\n")
        writes += 1

    _append_audit_event(
        em_cfg["audit_log"],
        {
            "event": "manifest_signed_and_approved",
            "export_id": signed["export_id"],
            "manifest_sha256": signed["manifest_sha256"],
            "bundle_sha256": signed["bundle_sha256"],
            "file_count": signed["file_count"],
            "four_eyes": signed["four_eyes"],
            "approvers": [a["actor"] for a in approvals],
            "key_version": signed["key_version"],
        },
    )
    writes += 1

    latency_ms = (time.monotonic() - t0) * 1000.0
    _enforce_io_budget(em_cfg["io_budget"], reads=1, writes=writes, latency_ms=latency_ms)
    return signed


def verify_and_gate_upload(
    cfg: Mapping[str, Any],
    *,
    export_dir: str | pathlib.Path,
    actor: dict | None,
    signing_key: bytes,
) -> dict[str, Any]:
    """Verify signed export manifest, approvals, and per-file SHA-256 integrity before permitting upload."""
    rbac.require_role(actor, "export.upload")
    key_bytes = _validate_signing_key(signing_key)
    t0 = time.monotonic()
    em_cfg = cfg["export_manifest"]
    root = pathlib.Path(export_dir)
    manifest_path = root / str(em_cfg["manifest_filename"])
    audit_log = em_cfg["audit_log"]

    def _refuse(code: str, export_id: str = "") -> ExportUploadRefusedError:
        _append_audit_event(
            audit_log,
            {
                "event": "upload_refused",
                "export_id": export_id,
                "reason_code": code,
                "actor": str((actor or {}).get("user") or "unknown"),
            },
        )
        return ExportUploadRefusedError(code)

    if not manifest_path.is_file():
        raise _refuse("manifest_missing")

    reads = 1
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise _refuse("manifest_corrupt") from exc
    if not isinstance(manifest, dict):
        raise _refuse("manifest_corrupt")

    export_id = str(manifest.get("export_id") or "")
    approvals = manifest.get("approvals")
    if not isinstance(approvals, list) or not approvals:
        raise _refuse("owner_approval_missing", export_id)

    owners = [a for a in approvals if isinstance(a, dict) and a.get("kind") == "accountable_owner" and a.get("role") == "lead" and str(a.get("actor") or "").strip()]
    if not owners:
        raise _refuse("owner_approval_missing", export_id)
    owner_user = str(owners[0]["actor"]).strip()

    seconds = [a for a in approvals if isinstance(a, dict) and a.get("kind") == "second_approver" and a.get("role") == "lead" and str(a.get("actor") or "").strip()]
    if bool(em_cfg.get("require_second_approver", False)) and not seconds:
        raise _refuse("second_approver_missing", export_id)
    if any(str(s["actor"]).strip() == owner_user for s in seconds):
        raise _refuse("four_eyes_same_actor", export_id)

    recorded_sig = str(manifest.get("signature") or "")
    recorded_msha = str(manifest.get("manifest_sha256") or "")
    canon = canonical_manifest_bytes(manifest)
    expected_msha = hashlib.sha256(canon).hexdigest()
    expected_sig = hmac.new(key_bytes, canon, hashlib.sha256).hexdigest()
    if not (recorded_sig and recorded_msha and hmac.compare_digest(recorded_msha, expected_msha) and hmac.compare_digest(recorded_sig, expected_sig)):
        raise _refuse("signature_invalid", export_id)

    listed_files = manifest.get("files")
    if not isinstance(listed_files, list) or not listed_files:
        raise _refuse("empty_export_bundle", export_id)

    listed_by_path: dict[str, dict[str, Any]] = {}
    for entry in listed_files:
        if not isinstance(entry, dict) or not entry.get("path"):
            raise _refuse("manifest_corrupt", export_id)
        listed_by_path[str(entry["path"])] = entry

    actual_files, excluded, disk_reads = _collect_export_files(root, manifest_filename=str(em_cfg["manifest_filename"]))
    reads += disk_reads
    if excluded:
        raise _refuse("secret_file_in_export", export_id)

    actual_by_path = {f["path"]: f for f in actual_files}
    for rel_path, expected_entry in sorted(listed_by_path.items()):
        if rel_path not in actual_by_path:
            raise _refuse("listed_file_missing", export_id)
        act = actual_by_path[rel_path]
        if int(act["size_bytes"]) != int(expected_entry.get("size_bytes", -1)) or not hmac.compare_digest(
            str(act["sha256"]), str(expected_entry.get("sha256") or "")
        ):
            raise _refuse("file_hash_tampered", export_id)

    for rel_path in actual_by_path:
        if rel_path not in listed_by_path:
            raise _refuse("unlisted_file_detected", export_id)

    prior_events = read_and_verify_audit_chain(audit_log)
    reads += 1
    already_authorized = any(
        e.get("event") == "upload_authorized"
        and e.get("export_id") == export_id
        and e.get("manifest_sha256") == expected_msha
        for e in prior_events
    )

    writes = 0
    if not already_authorized:
        _append_audit_event(
            audit_log,
            {
                "event": "upload_authorized",
                "export_id": export_id,
                "manifest_sha256": expected_msha,
                "file_count": len(listed_by_path),
                "four_eyes": len(seconds) >= 1,
                "actor": str((actor or {}).get("user") or "unknown"),
            },
        )
        writes += 1

    if export_id:
        sovereignty_audit.record_if_configured(
            cfg,
            run_id=export_id,
            step="upload",
            actor=actor,
            content_sha256=expected_msha,
            target=str(em_cfg["manifest_filename"]),
            outcome="authorized",
            byte_count=sum(int(f.get("size_bytes", 0)) for f in actual_files),
            metadata={"file_count": len(listed_by_path), "four_eyes": len(seconds) >= 1},
        )

    latency_ms = (time.monotonic() - t0) * 1000.0
    io_usage = _enforce_io_budget(em_cfg["io_budget"], reads=reads, writes=writes, latency_ms=latency_ms)

    return {
        "upload_allowed": True,
        "export_id": export_id,
        "manifest_sha256": expected_msha,
        "file_count": len(listed_by_path),
        "four_eyes": len(seconds) >= 1,
        "idempotent_replay": already_authorized,
        "io_usage": io_usage,
    }
