"""ORCH-43 ([DM-SOV 9/14]): Federated two-country target design note verifier and stop-order gate.

Trace: ORCH-43 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-43
Gherkin: features/backlog/orch_43.feature
Debts addressed: DEBT-ORCH-CD7307AC, DEBT-ORCH-36A6BA22, DEBT-ORCH-4694F7D6

Validates the two-country federated decision-model target architecture (Türkiye `TR`
and UAE `AE` banking subsidiaries) against all DM-SOV 9/14 invariants:
  1. Shared open-weight base model (`Qwen/Qwen3.5-9B`) deployed independently per country.
  2. Active-active dual-site in-country raw-data residency per subsidiary (`TR`, `AE`).
  3. In-country LoRA training exclusively on anonymized domestic records.
  4. Adapter-only cross-border transfer (`raw_data_egress_allowed == False`) behind a
     signed hashed manifest and mandatory four-eyes human approval.
  5. Group federated averaging (`FedAvg`) and signed adapter redistribution.
  6. Per-country local specialization adapter layered with the redistributed group adapter.
  7. Per-country AND group locked evaluation sets with automatic `keep_or_revert`.
  8. Country-exclusive cryptographic keys (`TR` and `AE` KMS aliases strictly disjoint).
  9. Per-country append-only audit store and human `Accountable` (model never Accountable).
 10. Local regulator audit readiness from sovereign in-country evidence.
 11. Strictly marked `roadmap` — any claim asserting production/running status fails closed.
 12. Live deployment/rollout remains blocked under the stop-order gate until lifted by the
     human owner with non-self-approved digest-matched authorization.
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
    from ..mask import mask as _mask
    from ..temporal_memory_audit import iter_jsonl_lines, read_last_nonempty_line
    from . import rbac

DESIGN_PACK_SCHEMA_VERSION = "federated-two-country-design-v1"
GENESIS_HASH = "0" * 64
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_NON_HUMAN_TOKEN_RE = re.compile(r"(?:^|[_.\-\s])(?:model|llm|agent|bot|worker|qwen|lora)(?:$|[_.\-\s])", re.IGNORECASE)
_RUNNING_CLAIM_RE = re.compile(
    r"\b(?:currently\s+running\s+in\s+production|live\s+in\s+production|active\s+in\s+production|deployed\s+in\s+production)\b",
    re.IGNORECASE,
)

CANONICAL_TWO_COUNTRY_DESIGN_SPEC: dict[str, Any] = {
    "lifecycle_status": "roadmap",
    "shared_base_model": {
        "model_id": "Qwen/Qwen3.5-9B",
        "open_weight": True,
        "deployed_per_country_boundary": True,
    },
    "cross_border_transfer": {
        "adapter_only": True,
        "raw_data_egress_allowed": False,
        "signed_hashed_manifest_required": True,
        "four_eyes_approval_required": True,
    },
    "group_federation": {
        "algorithm": "FedAvg",
        "redistribution_policy": "Signed SHA-256 verified group LoRA redistribution to TR and AE",
        "summary": "Target roadmap architecture for adapter-only group FedAvg and signed redistribution.",
    },
    "evaluation_gate": {
        "per_country_locked_eval": True,
        "group_locked_eval": True,
        "keep_or_revert_enabled": True,
    },
    "subsidiaries": {
        "TR": {
            "country_label": "Türkiye",
            "active_active_sites": ["tr-west-1", "tr-central-1"],
            "in_country_anonymized_lora_training": True,
            "local_adapter_enabled": True,
            "kms_key_alias": "kms/tr-subsidiary-sovereignty-cmk-v1",
            "audit_store_scope": "TR_IN_COUNTRY_APPEND_ONLY",
            "accountable_human_role": "country_sovereignty_officer_tr",
            "accountable_human_kind": "human",
            "local_regulator_audit_ready": True,
            "regulator_scope": "TR_BANKING_AND_DATA_PROTECTION_AUTHORITY",
        },
        "AE": {
            "country_label": "UAE",
            "active_active_sites": ["ae-north-1", "ae-south-1"],
            "in_country_anonymized_lora_training": True,
            "local_adapter_enabled": True,
            "kms_key_alias": "kms/ae-subsidiary-sovereignty-cmk-v1",
            "audit_store_scope": "AE_IN_COUNTRY_APPEND_ONLY",
            "accountable_human_role": "country_sovereignty_officer_ae",
            "accountable_human_kind": "human",
            "local_regulator_audit_ready": True,
            "regulator_scope": "AE_BANKING_AND_DATA_PROTECTION_AUTHORITY",
        },
    },
    "group_accountable_human_role": "group_sovereignty_owner",
    "group_accountable_human_kind": "human",
    "group_audit_store_scope": "GROUP_APPEND_ONLY_HASH_CHAIN",
}


class FederatedTwoCountryDesignError(RuntimeError):
    """Fail-closed error raised on running claims, sovereignty violations, stop-order holds, tamper, or budget breaches."""

    def __init__(self, reason_code: str, message: str | None = None) -> None:
        self.reason_code = str(reason_code)
        super().__init__(message or f"federated two-country design check failed ({self.reason_code})")


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(_canonical_bytes(obj)).hexdigest()


def _atomic_write_bytes(path: pathlib.Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _validate_design_id(design_id: str) -> str:
    val = str(design_id or "").strip()
    if not _SAFE_ID_RE.match(val) or ".." in val:
        raise FederatedTwoCountryDesignError("invalid_design_id", f"unsafe or empty design_id: {design_id!r}")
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
        or int(io_budget.get("max_network_calls", 0)) != 0
        or latency_ms > float(io_budget["max_latency_ms"])
    ):
        raise FederatedTwoCountryDesignError(
            "io_budget_exceeded",
            f"federated two-country design I/O budget exceeded: usage={usage} budget={dict(io_budget)}",
        )
    return usage


def _scan_strings_for_running_claims(obj: Any) -> None:
    if isinstance(obj, str):
        if _RUNNING_CLAIM_RE.search(obj):
            raise FederatedTwoCountryDesignError(
                "roadmap_claimed_as_running_forbidden",
                "roadmap design specification must never claim federated target is running in production",
            )
    elif isinstance(obj, Mapping):
        for v in obj.values():
            _scan_strings_for_running_claims(v)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _scan_strings_for_running_claims(item)


def verify_design_note_markdown(markdown_text: str) -> dict[str, Any]:
    """Verify a Markdown design note is marked roadmap and contains zero production-running claims."""
    text = str(markdown_text or "")
    if _RUNNING_CLAIM_RE.search(text):
        raise FederatedTwoCountryDesignError(
            "roadmap_claimed_as_running_forbidden",
            "design note contains forbidden claim that the federated target is running in production",
        )
    if "roadmap" not in text.lower():
        raise FederatedTwoCountryDesignError(
            "roadmap_marker_missing",
            "design note must explicitly mark the federated two-country architecture as roadmap",
        )
    return {"roadmap_marked": True, "running_claims_detected": 0}


def validate_two_country_design_spec(
    fd_cfg: Mapping[str, Any],
    *,
    design_spec: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate all DM-SOV 9/14 two-country federated architecture and roadmap-only invariants fail-closed."""
    if (
        fd_cfg.get("enabled") is not True
        or fd_cfg.get("roadmap_only") is not True
        or fd_cfg.get("forbid_running_claims") is not True
    ):
        raise FederatedTwoCountryDesignError(
            "design_policy_disabled",
            "federated_two_country_design policy invariants must stay enabled",
        )

    if str(design_spec.get("lifecycle_status") or "").strip().lower() != "roadmap":
        raise FederatedTwoCountryDesignError(
            "roadmap_claimed_as_running_forbidden",
            "federated two-country design lifecycle_status must stay strictly 'roadmap'",
        )
    _scan_strings_for_running_claims(design_spec)

    model = design_spec.get("shared_base_model") or {}
    expected_model = str(fd_cfg.get("base_model_id") or "Qwen/Qwen3.5-9B").strip()
    if (
        str(model.get("model_id") or "").strip() != expected_model
        or model.get("open_weight") is not True
        or model.get("deployed_per_country_boundary") is not True
    ):
        raise FederatedTwoCountryDesignError(
            "invalid_shared_base_model",
            f"shared_base_model must declare open-weight {expected_model!r} deployed per country boundary",
        )

    xfer = design_spec.get("cross_border_transfer") or {}
    if xfer.get("raw_data_egress_allowed") is not False or xfer.get("adapter_only") is not True:
        raise FederatedTwoCountryDesignError(
            "raw_data_cross_border_forbidden",
            "cross-border transfer must be adapter-only with raw_data_egress_allowed=False",
        )
    if (
        xfer.get("signed_hashed_manifest_required") is not True
        or xfer.get("four_eyes_approval_required") is not True
    ):
        raise FederatedTwoCountryDesignError(
            "cross_border_transfer_controls_missing",
            "cross-border adapter transfer requires signed hashed manifest and four-eyes approval",
        )

    fed = design_spec.get("group_federation") or {}
    if str(fed.get("algorithm") or "").strip() != "FedAvg" or not str(fed.get("redistribution_policy") or "").strip():
        raise FederatedTwoCountryDesignError(
            "invalid_group_federation",
            "group_federation must specify FedAvg and redistribution_policy",
        )

    ev = design_spec.get("evaluation_gate") or {}
    if (
        ev.get("per_country_locked_eval") is not True
        or ev.get("group_locked_eval") is not True
        or ev.get("keep_or_revert_enabled") is not True
    ):
        raise FederatedTwoCountryDesignError(
            "locked_eval_keep_or_revert_required",
            "evaluation_gate requires per-country locked eval, group locked eval, and keep-or-revert",
        )

    if (
        str(design_spec.get("group_accountable_human_kind") or "").strip().lower() != "human"
        or not str(design_spec.get("group_accountable_human_role") or "").strip()
        or _NON_HUMAN_TOKEN_RE.search(str(design_spec.get("group_accountable_human_role") or ""))
    ):
        raise FederatedTwoCountryDesignError(
            "human_accountable_required",
            "group level requires an explicit human Accountable role",
        )

    required_countries = sorted(str(c).strip().upper() for c in (fd_cfg.get("countries") or []))
    subs = design_spec.get("subsidiaries") or {}
    seen_keys: set[str] = set()
    seen_sites: set[str] = set()

    for cc in required_countries:
        sub = subs.get(cc)
        if not isinstance(sub, Mapping):
            raise FederatedTwoCountryDesignError(
                "missing_country_subsidiary",
                f"missing required subsidiary design entry for country {cc!r}",
            )
        sites = [str(s).strip() for s in (sub.get("active_active_sites") or []) if str(s).strip()]
        if len(sites) < 2 or len(set(sites)) != len(sites) or not seen_sites.isdisjoint(sites):
            raise FederatedTwoCountryDesignError(
                "active_active_pair_required",
                f"country {cc!r} must declare >= 2 distinct country-exclusive active-active sites",
            )
        seen_sites.update(sites)

        if sub.get("in_country_anonymized_lora_training") is not True:
            raise FederatedTwoCountryDesignError(
                "in_country_lora_training_required",
                f"country {cc!r} must enforce in-country LoRA training on anonymized data",
            )
        if sub.get("local_adapter_enabled") is not True:
            raise FederatedTwoCountryDesignError(
                "per_country_local_adapter_required",
                f"country {cc!r} must maintain a per-country local adapter",
            )

        kms_key = str(sub.get("kms_key_alias") or "").strip()
        if not kms_key or kms_key in seen_keys:
            raise FederatedTwoCountryDesignError(
                "shared_country_key_forbidden",
                f"country {cc!r} requires a unique country-exclusive cryptographic key alias",
            )
        seen_keys.add(kms_key)

        if not str(sub.get("audit_store_scope") or "").strip():
            raise FederatedTwoCountryDesignError(
                "per_country_audit_store_required",
                f"country {cc!r} requires a dedicated in-country audit store",
            )

        acc_kind = str(sub.get("accountable_human_kind") or "").strip().lower()
        acc_role = str(sub.get("accountable_human_role") or "").strip()
        if acc_kind != "human" or not acc_role or _NON_HUMAN_TOKEN_RE.search(acc_role):
            raise FederatedTwoCountryDesignError(
                "human_accountable_required",
                f"country {cc!r} requires a human Accountable role (never a model)",
            )

        if sub.get("local_regulator_audit_ready") is not True or not str(sub.get("regulator_scope") or "").strip():
            raise FederatedTwoCountryDesignError(
                "local_regulator_audit_required",
                f"country {cc!r} must specify sovereign local regulator audit readiness",
            )

    return {
        "base_model_id": expected_model,
        "countries": required_countries,
        "running_claims_detected": 0,
        "spec_sha256": _sha256_canonical(design_spec),
        "target_state": "roadmap",
    }


def _append_audit_entry(audit_path: pathlib.Path, *, payload: dict[str, Any]) -> tuple[int, int]:
    """Append one hash-chained audit record using bounded backward tail read; return (reads, writes)."""
    reads = 0
    prev_hash = GENESIS_HASH
    if audit_path.is_file():
        reads += 1
        last_line = read_last_nonempty_line(audit_path)
        if last_line:
            last_obj = json.loads(last_line)
            prev_hash = str(last_obj.get("entry_sha256") or GENESIS_HASH)
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    record_body = {**payload, "prev_entry_sha256": prev_hash}
    entry_sha = _sha256_canonical(record_body)
    full_entry = {**record_body, "entry_sha256": entry_sha}
    with audit_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(full_entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n")
    return reads, 1


def evaluate_and_store_design_pack(
    fd_cfg: Mapping[str, Any],
    *,
    design_id: str,
    design_spec: Mapping[str, Any],
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Validate and atomically store a roadmap-only two-country federated design pack locally."""
    rbac.require_role(dict(actor) if actor else None, "federated.design.evaluate")
    t0 = time.monotonic()
    clean_id = _validate_design_id(design_id)
    validated = validate_two_country_design_spec(fd_cfg, design_spec=design_spec)

    stop_order_active = bool(fd_cfg.get("deployment_stop_order_active", True))
    live_allowed = bool(fd_cfg.get("allow_live_deployment", False) and not stop_order_active)

    reads = 0
    writes = 0
    pack_path = pathlib.Path(str(fd_cfg["packs_dir"])) / clean_id / "design_pack.json"

    if pack_path.is_file():
        reads += 1
        existing = json.loads(pack_path.read_text(encoding="utf-8"))
        if existing.get("spec_sha256") == validated["spec_sha256"]:
            usage = _enforce_io_budget(
                fd_cfg["io_budget"],
                reads=reads,
                writes=0,
                latency_ms=(time.monotonic() - t0) * 1000.0,
            )
            replay = dict(existing)
            replay["idempotent_replay"] = True
            replay["io_usage"] = usage
            return replay
        raise FederatedTwoCountryDesignError(
            "conflicting_design_id_payload",
            f"design_id {clean_id!r} already exists with a different design specification digest",
        )

    actor_role = _mask(str((actor or {}).get("role") or "unknown"))
    pack_body: dict[str, Any] = {
        "actor_role": actor_role,
        "base_model_id": validated["base_model_id"],
        "countries": validated["countries"],
        "deployment_stop_order_active": stop_order_active,
        "design_id": clean_id,
        "design_spec": design_spec,
        "live_deployment_allowed": live_allowed,
        "pack_path": str(pack_path),
        "running_claims_detected": 0,
        "schema_version": DESIGN_PACK_SCHEMA_VERSION,
        "spec_sha256": validated["spec_sha256"],
        "status": "verified_roadmap_design",
        "target_state": "roadmap",
    }
    design_sha = _sha256_canonical(pack_body)
    stored_doc = {**pack_body, "design_sha256": design_sha}
    _atomic_write_bytes(pack_path, _canonical_bytes(stored_doc))
    writes += 1

    audit_reads, audit_writes = _append_audit_entry(
        pathlib.Path(str(fd_cfg["audit_log"])),
        payload={
            "actor_role": actor_role,
            "base_model_id": validated["base_model_id"],
            "countries": validated["countries"],
            "deployment_stop_order_active": stop_order_active,
            "design_id": clean_id,
            "design_sha256": design_sha,
            "event": "federated_two_country_design_verified",
            "target_state": "roadmap",
            "timestamp_utc": _utc_now_iso(),
        },
    )
    reads += audit_reads
    writes += audit_writes

    usage = _enforce_io_budget(
        fd_cfg["io_budget"],
        reads=reads,
        writes=writes,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    result = dict(stored_doc)
    result["idempotent_replay"] = False
    result["io_usage"] = usage
    return result


def read_design_pack(
    fd_cfg: Mapping[str, Any],
    *,
    design_id: str,
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Read and SHA-256-verify a stored federated two-country design pack within I/O budget."""
    rbac.require_role(dict(actor) if actor else None, "federated.design.read")
    t0 = time.monotonic()
    clean_id = _validate_design_id(design_id)
    pack_path = pathlib.Path(str(fd_cfg["packs_dir"])) / clean_id / "design_pack.json"
    if not pack_path.is_file():
        raise FederatedTwoCountryDesignError("design_pack_not_found", f"design pack not found for {clean_id!r}")

    doc = json.loads(pack_path.read_text(encoding="utf-8"))
    recorded_sha = str(doc.get("design_sha256") or "")
    body = {k: v for k, v in doc.items() if k != "design_sha256"}
    if not hmac.compare_digest(recorded_sha, _sha256_canonical(body)):
        raise FederatedTwoCountryDesignError("design_pack_tampered", f"tampered design pack detected for {clean_id!r}")

    usage = _enforce_io_budget(
        fd_cfg["io_budget"],
        reads=1,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    out = dict(doc)
    out["io_usage"] = usage
    return out


def assert_live_rollout_authorized(
    fd_cfg: Mapping[str, Any],
    *,
    design_id: str,
    owner_lift_approval: Mapping[str, Any] | None,
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Fail-closed governance stop-order gate blocking live two-country rollout until explicit human owner lift."""
    rbac.require_role(dict(actor) if actor else None, "federated.design.rollout_authorize")
    t0 = time.monotonic()

    if fd_cfg.get("deployment_stop_order_active", True) is not False or fd_cfg.get("allow_live_deployment") is not True:
        raise FederatedTwoCountryDesignError(
            "stop_order_hold_active",
            "live two-country federated rollout is blocked while deployment_stop_order_active is true",
        )

    stored = read_design_pack(fd_cfg, design_id=design_id, actor=actor)
    reads = 1

    approval = dict(owner_lift_approval or {})
    approver = str(approval.get("approved_by") or "").strip()
    approver_role = str(approval.get("approved_by_role") or "").strip()
    approver_kind = str(approval.get("approver_kind") or "").strip().lower()
    decision = str(approval.get("decision") or "").strip()
    approved_sha = str(approval.get("design_sha256") or "").strip().lower()
    caller_user = str((actor or {}).get("user") or "").strip()

    if approver_kind != "human" or _NON_HUMAN_TOKEN_RE.search(approver):
        raise FederatedTwoCountryDesignError(
            "model_approver_forbidden",
            "stop-order lift authorization must come from a human owner, never a model",
        )
    if not approver or approver == caller_user:
        raise FederatedTwoCountryDesignError(
            "self_approval_forbidden",
            "requesting actor cannot self-approve lifting the governance stop order",
        )
    if approver_role != "owner" or decision != "lift_stop_order_for_rollout":
        raise FederatedTwoCountryDesignError(
            "invalid_owner_lift_approval",
            "live rollout requires approved_by_role='owner' and decision='lift_stop_order_for_rollout'",
        )
    if not hmac.compare_digest(approved_sha, str(stored["design_sha256"])):
        raise FederatedTwoCountryDesignError(
            "approval_digest_mismatch",
            "owner stop-order lift digest does not match stored design_sha256",
        )

    audit_reads, audit_writes = _append_audit_entry(
        pathlib.Path(str(fd_cfg["audit_log"])),
        payload={
            "actor_role": _mask(str((actor or {}).get("role") or "unknown")),
            "approved_by_role": "owner",
            "approver_kind": "human",
            "design_id": stored["design_id"],
            "design_sha256": stored["design_sha256"],
            "event": "federated_two_country_stop_order_lifted",
            "timestamp_utc": _utc_now_iso(),
        },
    )
    reads += audit_reads
    usage = _enforce_io_budget(
        fd_cfg["io_budget"],
        reads=reads,
        writes=audit_writes,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    return {
        "design_id": stored["design_id"],
        "design_sha256": stored["design_sha256"],
        "io_usage": usage,
        "live_rollout_authorized": True,
    }


def verify_audit_chain(fd_cfg: Mapping[str, Any], *, actor: Mapping[str, Any] | None) -> dict[str, Any]:
    """Stream-verify the local federated two-country design audit log hash chain within I/O budget."""
    rbac.require_role(dict(actor) if actor else None, "federated.design.read")
    t0 = time.monotonic()
    audit_path = pathlib.Path(str(fd_cfg["audit_log"]))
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
                raise FederatedTwoCountryDesignError(
                    "audit_chain_tampered",
                    f"tampered federated two-country design audit log at entry {count + 1}",
                )
            expected_prev = actual_sha
            count += 1
    usage = _enforce_io_budget(
        fd_cfg["io_budget"],
        reads=reads,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    return {"valid": True, "entries": count, "head_sha256": expected_prev, "io_usage": usage}


@activity.defn(name="evaluate_federated_two_country_design_activity")
async def evaluate_federated_two_country_design_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Temporal activity validating and persisting the roadmap-only federated two-country design pack."""
    return evaluate_and_store_design_pack(
        payload["fd_cfg"],
        design_id=str(payload["design_id"]),
        design_spec=dict(payload["design_spec"]),
        actor=payload.get("actor"),
    )


@workflow.defn(name="FederatedTwoCountryDesignWorkflow")
class FederatedTwoCountryDesignWorkflow:
    """Deterministic Temporal workflow orchestrating federated two-country design verification (ORCH-43)."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            evaluate_federated_two_country_design_activity,
            payload,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )
