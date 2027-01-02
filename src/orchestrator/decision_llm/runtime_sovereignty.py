"""ORCH-38 ([DM-SOV 4/14]): Isolated rented runtime, approved region, owner-only access gate.

Trace: ORCH-38 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-38
Gherkin: features/backlog/orch_38.feature

Verifies rented runtime/project attestations against the access policy loaded exclusively
from the single configuration loader (`cfg["runtime_sovereignty"]`):
- Dedicated, isolated runtime/project matching `dedicated_project_id`
- Approved region residency (`region in approved_regions`)
- Least-privilege owner-only access (`sharing == "owner_only"`, `public_access == False`,
  at most `max_principals == 1`, every principal in `allowed_owner_principals` with role `owner`)
- Strong MFA authentication (`mfa_verified is True` and `auth_method in allowed_auth_methods`)

Runs block fail-closed on any violation, recording an append-only hash-chained masked audit entry.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
import json
import pathlib
import time
from typing import Any, Mapping

from .. import config as _cfg_mod
from ..mask import mask as _mask
from . import rbac, sovereignty_audit

SCHEMA_VERSION = "runtime-sovereignty-attestation-v1"
GENESIS_HASH = "0" * 64
STRONG_AUTH_METHODS = frozenset({"oauth2_mfa", "hardware_key_mfa", "oidc_pkce_mfa", "webauthn_mfa"})


class RuntimeSovereigntyError(RuntimeError):
    """Base error for rented runtime sovereignty policy and audit violations."""


class RuntimeAccessBlockedError(RuntimeSovereigntyError):
    """Raised fail-closed whenever a rented runtime fails isolation, region, sharing, MFA, or I/O budget checks."""

    def __init__(self, reason_code: str, message: str | None = None) -> None:
        self.reason_code = str(reason_code)
        super().__init__(message or f"rented runtime execution blocked ({self.reason_code})")


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
        raise RuntimeAccessBlockedError(
            "io_budget_exceeded",
            f"runtime sovereignty I/O budget exceeded (reads={reads}/{io_budget['max_reads']}, "
            f"writes={writes}/{io_budget['max_writes']}, latency_ms={usage['latency_ms']}/{io_budget['max_latency_ms']})",
        )
    return usage


def canonical_attestation_digest(snapshot: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 digest of a runtime attestation snapshot."""
    canonical = json.dumps(dict(snapshot), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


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
    """Read and verify the hash-chained runtime sovereignty audit log fail-closed."""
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
            raise RuntimeSovereigntyError(f"audit chain broken at line {idx}: prev_entry_sha256 mismatch")
        recorded_sha = str(obj.get("entry_sha256") or "")
        core = {k: v for k, v in obj.items() if k != "entry_sha256"}
        computed_sha = hashlib.sha256(
            json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        if not hmac.compare_digest(recorded_sha, computed_sha):
            raise RuntimeSovereigntyError(f"audit chain broken at line {idx}: entry_sha256 mismatch")
        expected_prev = recorded_sha
        events.append(obj)
    return events


def _load_snapshot(rs_cfg: Mapping[str, Any], runtime_snapshot: Mapping[str, Any] | None) -> tuple[dict[str, Any], int]:
    if runtime_snapshot is not None:
        if not isinstance(runtime_snapshot, Mapping):
            raise RuntimeAccessBlockedError("attestation_corrupt", "runtime_snapshot must be a JSON object")
        return dict(runtime_snapshot), 0

    att_path = pathlib.Path(str(rs_cfg.get("attestation_file") or ""))
    if not att_path.is_file():
        raise RuntimeAccessBlockedError("attestation_missing", "runtime attestation snapshot file is missing")
    try:
        loaded = json.loads(att_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeAccessBlockedError("attestation_corrupt", "runtime attestation snapshot is not valid JSON") from exc
    if not isinstance(loaded, dict):
        raise RuntimeAccessBlockedError("attestation_corrupt", "runtime attestation snapshot must be a JSON object")
    return loaded, 1


def _evaluate_policy(rs_cfg: Mapping[str, Any], snap: Mapping[str, Any]) -> tuple[str | None, str]:
    if not bool(rs_cfg.get("enabled", True)):
        return "policy_disabled", "runtime_sovereignty policy must be enabled before rented execution"

    if bool(rs_cfg.get("require_dedicated_runtime", True)) and snap.get("dedicated") is not True:
        return "runtime_not_dedicated", "rented runtime is not marked dedicated/isolated"

    expected_project = str(rs_cfg.get("dedicated_project_id") or "").strip()
    actual_project = str(snap.get("project_id") or "").strip()
    if not actual_project or actual_project != expected_project:
        return "project_mismatch", f"runtime project_id {actual_project!r} does not match dedicated policy project"

    approved_regions = {str(r).strip() for r in (rs_cfg.get("approved_regions") or []) if str(r).strip()}
    region = str(snap.get("region") or "").strip()
    if not region or region not in approved_regions:
        return "region_unapproved", f"runtime region {region!r} is outside approved regions"

    if snap.get("public_access") is True:
        return "public_access_enabled", "public runtime or link sharing is forbidden"

    required_sharing = str(rs_cfg.get("required_sharing") or "owner_only").strip()
    sharing = str(snap.get("sharing") or "").strip()
    if sharing != required_sharing:
        return "sharing_not_owner_only", f"runtime sharing {sharing!r} violates {required_sharing!r}"

    principals = snap.get("principals")
    max_principals = int(rs_cfg.get("max_principals", 1))
    if not isinstance(principals, list) or len(principals) == 0:
        return "unauthorized_principal", "runtime attestation lists zero principals"
    if len(principals) > max_principals:
        return "extra_principals_present", f"runtime lists {len(principals)} principals (max {max_principals})"

    allowed_owners = {str(p).strip() for p in (rs_cfg.get("allowed_owner_principals") or []) if str(p).strip()}
    for entry in principals:
        if not isinstance(entry, Mapping):
            return "unauthorized_principal", "malformed runtime principal entry"
        pid = str(entry.get("id") or "").strip()
        prole = str(entry.get("role") or "").strip()
        if not pid or pid not in allowed_owners:
            return "unauthorized_principal", "runtime principal is not in allowed_owner_principals"
        if prole != "owner":
            return "principal_role_not_least_privilege_owner", f"principal role {prole!r} must be least-privilege 'owner'"

    if bool(rs_cfg.get("require_mfa", True)) and snap.get("mfa_verified") is not True:
        return "mfa_not_verified", "multi-factor authentication is not verified for rented runtime session"

    allowed_auth = {str(m).strip() for m in (rs_cfg.get("allowed_auth_methods") or []) if str(m).strip()}
    auth_method = str(snap.get("auth_method") or "").strip()
    if not auth_method or auth_method not in allowed_auth or auth_method not in STRONG_AUTH_METHODS:
        return "weak_auth_method", f"authentication method {auth_method!r} is not an approved strong MFA method"

    return None, "ok"


def verify_and_gate_runtime(
    cfg: Mapping[str, Any],
    *,
    runtime_snapshot: Mapping[str, Any] | None = None,
    actor: dict | None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Verify isolated rented runtime region, owner-only sharing, and MFA against policy; block fail-closed on failure."""
    rbac.require_role(actor, "runtime.sovereignty.check")
    t0 = time.monotonic()
    rs_cfg = cfg["runtime_sovereignty"]
    audit_log = rs_cfg["audit_log"]
    actor_user = str((actor or {}).get("user") or "unknown")

    try:
        snap, reads = _load_snapshot(rs_cfg, runtime_snapshot)
    except RuntimeAccessBlockedError as exc:
        _append_audit_event(
            audit_log,
            {
                "event": "runtime_blocked",
                "run_id": str(run_id or "unspecified"),
                "reason_code": exc.reason_code,
                "actor": actor_user,
            },
        )
        raise

    digest = canonical_attestation_digest(snap)
    resolved_run_id = str(run_id or f"sov-{digest[:12]}")

    reason_code, detail = _evaluate_policy(rs_cfg, snap)
    if reason_code is not None:
        _append_audit_event(
            audit_log,
            {
                "event": "runtime_blocked",
                "run_id": resolved_run_id,
                "attestation_sha256": digest,
                "reason_code": reason_code,
                "region": str(snap.get("region") or ""),
                "sharing": str(snap.get("sharing") or ""),
                "mfa_verified": bool(snap.get("mfa_verified") is True),
                "actor": actor_user,
            },
        )
        sovereignty_audit.record_if_configured(
            cfg,
            run_id=resolved_run_id,
            step="access",
            actor=actor,
            content_sha256=digest,
            target=str(snap.get("project_id") or "rented-runtime"),
            outcome="refused",
            metadata={"reason_code": reason_code, "region": str(snap.get("region") or "")},
        )
        raise RuntimeAccessBlockedError(reason_code, detail)

    prior_events = read_and_verify_audit_chain(audit_log)
    reads += 1
    already_authorized = any(
        e.get("event") == "runtime_authorized"
        and e.get("run_id") == resolved_run_id
        and e.get("attestation_sha256") == digest
        for e in prior_events
    )

    writes = 0
    if not already_authorized:
        _append_audit_event(
            audit_log,
            {
                "event": "runtime_authorized",
                "schema": SCHEMA_VERSION,
                "run_id": resolved_run_id,
                "attestation_sha256": digest,
                "project_id": str(snap["project_id"]),
                "region": str(snap["region"]),
                "sharing": str(snap["sharing"]),
                "mfa_verified": True,
                "auth_method": str(snap["auth_method"]),
                "actor": actor_user,
            },
        )
        writes += 1

    sovereignty_audit.record_if_configured(
        cfg,
        run_id=resolved_run_id,
        step="access",
        actor=actor,
        content_sha256=digest,
        target=str(snap["project_id"]),
        outcome="authorized",
        metadata={
            "region": str(snap["region"]),
            "sharing": str(snap["sharing"]),
            "auth_method": str(snap["auth_method"]),
        },
    )

    latency_ms = (time.monotonic() - t0) * 1000.0
    io_usage = _enforce_io_budget(rs_cfg["io_budget"], reads=reads, writes=writes, latency_ms=latency_ms)

    return {
        "allowed": True,
        "schema": SCHEMA_VERSION,
        "run_id": resolved_run_id,
        "attestation_sha256": digest,
        "project_id": str(snap["project_id"]),
        "region": str(snap["region"]),
        "sharing": str(snap["sharing"]),
        "mfa_verified": True,
        "auth_method": str(snap["auth_method"]),
        "idempotent_replay": already_authorized,
        "io_usage": io_usage,
    }


def run_cli(argv: list[str] | None = None, *, env: Mapping[str, str] | None = None) -> tuple[int, dict[str, Any]]:
    """Execute the runtime sovereignty check CLI, returning (exit_code, structured_report)."""
    parser = argparse.ArgumentParser(
        description="Verify rented runtime isolation, approved region, owner-only sharing, and MFA policy (ORCH-38)."
    )
    parser.add_argument("--config", type=str, default=None, help="Path to orchestrator YAML config (single loader).")
    parser.add_argument("--snapshot", type=str, default=None, help="Optional path to runtime attestation JSON snapshot.")
    parser.add_argument("--run-id", type=str, default=None, help="Deterministic run identifier.")
    parser.add_argument("--actor-user", type=str, default="owner-lead", help="Authenticated actor identifier.")
    parser.add_argument("--actor-role", type=str, default="lead", help="Authenticated RBAC role.")
    args = parser.parse_args(argv)

    try:
        cfg = _cfg_mod.load(path=args.config, env=dict(env) if env is not None else None)
        if args.snapshot:
            cfg["runtime_sovereignty"]["attestation_file"] = str(pathlib.Path(args.snapshot).resolve())
        result = verify_and_gate_runtime(
            cfg,
            runtime_snapshot=None,
            actor={"user": args.actor_user, "role": args.actor_role},
            run_id=args.run_id,
        )
        return 0, result
    except RuntimeAccessBlockedError as exc:
        return 2, {
            "allowed": False,
            "run_id": str(args.run_id or "unspecified"),
            "reason_code": exc.reason_code,
            "error": str(exc),
        }
    except (PermissionError, _cfg_mod.ConfigError, RuntimeSovereigntyError) as exc:
        return 3, {
            "allowed": False,
            "run_id": str(args.run_id or "unspecified"),
            "reason_code": "policy_or_rbac_error",
            "error": str(exc),
        }
