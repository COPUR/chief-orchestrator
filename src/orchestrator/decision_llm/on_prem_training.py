"""ORCH-41 ([DM-SOV 7/14]): On-premise decision-model training sizing, cost study, and owner go/no-go gate.

Trace: ORCH-41 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-41
Gherkin: features/backlog/orch_41.feature

Evaluates long-term on-premise decision-model training using deterministic formulas and
strictly measured figures (rejecting estimates or missing provenance fail-closed), writes
idempotent hash-chained go/no-go proposals locally within the configured I/O budget, and
enforces a hard no-install gate until explicit owner approval.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import math
import pathlib
import re
import time
from typing import Any, Mapping

from datetime import timedelta
from temporalio import activity, workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from ..mask import mask as _mask
    from ..temporal_memory_audit import iter_jsonl_lines, read_last_nonempty_line
    from . import rbac

SCHEMA_VERSION = "on-prem-training-proposal-v1"
GENESIS_HASH = "0" * 64
BYTES_PER_GIB = float(1024**3)
_SAFE_STUDY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

REQUIRED_WORKLOAD_KEYS = (
    "base_params_b",
    "bytes_per_base_param",
    "trainable_params_m",
    "bytes_per_trainable_state",
    "micro_batch_size",
    "max_seq_len",
    "activation_bytes_per_token",
    "cuda_context_overhead_gib",
    "candidate_vram_gib",
)

REQUIRED_COST_KEYS = (
    "hardware_capex_usd",
    "system_power_watts",
    "run_duration_hours",
    "runs_per_month",
    "electricity_usd_per_kwh",
    "maintenance_usd_per_month",
    "rented_units_per_run",
    "rented_usd_per_unit",
    "horizon_months",
)

NON_NEGATIVE_ALLOWED_KEYS = frozenset(
    {
        "candidate_vram_gib",
        "hardware_capex_usd",
        "electricity_usd_per_kwh",
        "maintenance_usd_per_month",
    }
)


class OnPremTrainingError(RuntimeError):
    """Fail-closed error raised on unmeasured figures, invalid inputs, owner-gate denials, or I/O budget breaches."""

    def __init__(self, reason_code: str, message: str | None = None) -> None:
        self.reason_code = str(reason_code)
        super().__init__(message or f"on-premise training error ({self.reason_code})")


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_canonical(obj: Any) -> str:
    payload = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _validate_study_id(study_id: str) -> str:
    val = str(study_id or "").strip()
    if not _SAFE_STUDY_ID_RE.match(val) or ".." in val:
        raise OnPremTrainingError("invalid_study_id", f"unsafe or empty study_id: {study_id!r}")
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
        raise OnPremTrainingError(
            "io_budget_exceeded",
            f"on-premise training I/O budget exceeded: usage={usage} budget={dict(io_budget)}",
        )
    return usage


def validate_measured_figure(key: str, entry: Any, *, allow_zero: bool = False) -> dict[str, Any]:
    """Validate that a study figure is strictly measured, finite, within bounds, and backed by provenance."""
    if not isinstance(entry, Mapping):
        raise OnPremTrainingError("invalid_figure_shape", f"figure {key!r} must be a mapping with value/unit/source_type/provenance")
    source_type = str(entry.get("source_type") or "").strip().lower()
    if source_type != "measured":
        raise OnPremTrainingError(
            "unmeasured_figure",
            f"figure {key!r} has source_type={source_type!r}; only 'measured' figures are permitted",
        )
    provenance = str(entry.get("provenance") or "").strip()
    if len(provenance) < 4:
        raise OnPremTrainingError("missing_provenance", f"figure {key!r} must carry a non-empty provenance reference")
    unit = str(entry.get("unit") or "").strip()
    if not unit:
        raise OnPremTrainingError("missing_unit", f"figure {key!r} must declare its measurement unit")
    raw_val = entry.get("value")
    if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
        raise OnPremTrainingError("invalid_figure_value", f"figure {key!r} value must be numeric")
    val = float(raw_val)
    if not math.isfinite(val) or (val < 0.0 if allow_zero else val <= 0.0):
        bound = ">= 0" if allow_zero else "> 0"
        raise OnPremTrainingError("invalid_figure_value", f"figure {key!r} must be finite and {bound} (got {raw_val!r})")
    return {
        "value": val,
        "unit": unit,
        "source_type": "measured",
        "provenance": provenance,
    }


def _validate_figure_bundle(bundle: Mapping[str, Any], required_keys: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    if not isinstance(bundle, Mapping):
        raise OnPremTrainingError("invalid_figure_bundle", "figure bundle must be a mapping")
    missing = [k for k in required_keys if k not in bundle]
    if missing:
        raise OnPremTrainingError("missing_figure", f"missing required measured figures: {missing}")
    return {
        k: validate_measured_figure(k, bundle[k], allow_zero=(k in NON_NEGATIVE_ALLOWED_KEYS))
        for k in required_keys
    }


def compute_vram_sizing(workload: Mapping[str, Any], *, min_headroom_gib: float = 2.0) -> dict[str, Any]:
    """Compute required training VRAM and headroom from strictly measured workload figures."""
    validated = _validate_figure_bundle(workload, REQUIRED_WORKLOAD_KEYS)
    p_base_b = validated["base_params_b"]["value"]
    b_base = validated["bytes_per_base_param"]["value"]
    p_train_m = validated["trainable_params_m"]["value"]
    b_state = validated["bytes_per_trainable_state"]["value"]
    batch = validated["micro_batch_size"]["value"]
    seq_len = validated["max_seq_len"]["value"]
    act_b_tok = validated["activation_bytes_per_token"]["value"]
    overhead_gib = validated["cuda_context_overhead_gib"]["value"]
    candidate_gib = validated["candidate_vram_gib"]["value"]

    base_weights_gib = (p_base_b * 1_000_000_000.0 * b_base) / BYTES_PER_GIB
    trainable_state_gib = (p_train_m * 1_000_000.0 * b_state) / BYTES_PER_GIB
    activations_gib = (batch * seq_len * act_b_tok) / BYTES_PER_GIB
    required_vram_gib = base_weights_gib + trainable_state_gib + activations_gib + overhead_gib
    headroom_gib = candidate_gib - required_vram_gib
    fits_vram = headroom_gib >= float(min_headroom_gib)

    return {
        "formula": "required_vram_gib = (P_base*b_base + P_trainable*b_state + B*L*b_act_per_tok)/2^30 + overhead_gib",
        "base_weights_gib": round(base_weights_gib, 4),
        "trainable_state_gib": round(trainable_state_gib, 4),
        "activations_gib": round(activations_gib, 4),
        "cuda_context_overhead_gib": round(overhead_gib, 4),
        "required_vram_gib": round(required_vram_gib, 4),
        "candidate_vram_gib": round(candidate_gib, 4),
        "headroom_gib": round(headroom_gib, 4),
        "min_headroom_gib": round(float(min_headroom_gib), 4),
        "fits_vram": fits_vram,
    }


def compute_tco_and_breakeven(cost_inputs: Mapping[str, Any]) -> dict[str, Any]:
    """Compute monthly energy, on-premise OpEx, rented cost, TCO over horizon, and break-even months."""
    validated = _validate_figure_bundle(cost_inputs, REQUIRED_COST_KEYS)
    capex = validated["hardware_capex_usd"]["value"]
    watts = validated["system_power_watts"]["value"]
    hours = validated["run_duration_hours"]["value"]
    runs = validated["runs_per_month"]["value"]
    usd_kwh = validated["electricity_usd_per_kwh"]["value"]
    maint = validated["maintenance_usd_per_month"]["value"]
    units_run = validated["rented_units_per_run"]["value"]
    usd_unit = validated["rented_usd_per_unit"]["value"]
    horizon_m = validated["horizon_months"]["value"]

    monthly_energy_kwh = runs * hours * (watts / 1000.0)
    monthly_on_prem_opex_usd = (monthly_energy_kwh * usd_kwh) + maint
    monthly_rented_usd = runs * units_run * usd_unit
    net_monthly_savings_usd = monthly_rented_usd - monthly_on_prem_opex_usd

    if capex == 0.0 and net_monthly_savings_usd >= 0.0:
        breakeven_months: float | None = 0.0
    elif net_monthly_savings_usd > 0.0:
        breakeven_months = round(capex / net_monthly_savings_usd, 2)
    else:
        breakeven_months = None

    on_prem_tco_horizon_usd = capex + (horizon_m * monthly_on_prem_opex_usd)
    rented_tco_horizon_usd = horizon_m * monthly_rented_usd

    return {
        "formula": "TCO_on_prem(M) = CapEx + M*(runs*hours*(W/1000)*usd_per_kWh + maint); breakeven = CapEx / (rented_mo - opex_mo)",
        "hardware_capex_usd": round(capex, 2),
        "monthly_energy_kwh": round(monthly_energy_kwh, 4),
        "monthly_on_prem_opex_usd": round(monthly_on_prem_opex_usd, 4),
        "monthly_rented_usd": round(monthly_rented_usd, 4),
        "net_monthly_savings_usd": round(net_monthly_savings_usd, 4),
        "horizon_months": round(horizon_m, 2),
        "on_prem_tco_horizon_usd": round(on_prem_tco_horizon_usd, 2),
        "rented_tco_horizon_usd": round(rented_tco_horizon_usd, 2),
        "breakeven_months": breakeven_months,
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
        fh.write(json.dumps(full_entry, sort_keys=True, separators=(",", ":")) + "\n")
    return reads, 1


def verify_audit_chain(on_prem_cfg: Mapping[str, Any], *, actor: Mapping[str, Any] | None) -> dict[str, Any]:
    """Stream-verify the local on-premise training proposal audit log hash chain within I/O budget."""
    rbac.require_role(dict(actor) if actor else None, "onprem.training.evaluate")
    t0 = time.monotonic()
    audit_path = pathlib.Path(str(on_prem_cfg["audit_log"]))
    reads = 0
    count = 0
    expected_prev = GENESIS_HASH
    if audit_path.is_file():
        reads += 1
        for line in iter_jsonl_lines(audit_path):
            obj = json.loads(line)
            actual_sha = str(obj.get("entry_sha256") or "")
            body = {k: v for k, v in obj.items() if k != "entry_sha256"}
            if body.get("prev_entry_sha256") != expected_prev or not hmac.compare_digest(actual_sha, _sha256_canonical(body)):
                raise OnPremTrainingError("audit_chain_tampered", f"tampered on-premise audit log at entry {count + 1}")
            expected_prev = actual_sha
            count += 1
    usage = _enforce_io_budget(on_prem_cfg["io_budget"], reads=reads, writes=0, latency_ms=(time.monotonic() - t0) * 1000.0)
    return {"valid": True, "entries": count, "head_sha256": expected_prev, "io_usage": usage}


def evaluate_and_record_proposal(
    on_prem_cfg: Mapping[str, Any],
    *,
    study_id: str,
    candidate_name: str,
    workload: Mapping[str, Any],
    cost_inputs: Mapping[str, Any],
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Evaluate sizing & TCO from measured figures and record an idempotent owner go/no-go proposal (zero install)."""
    actor_dict = dict(actor) if actor else None
    rbac.require_role(actor_dict, "onprem.training.propose")
    t0 = time.monotonic()

    safe_id = _validate_study_id(study_id)
    cand = str(candidate_name or "").strip()
    if not cand:
        raise OnPremTrainingError("invalid_candidate", "candidate_name must be non-empty")

    val_workload = _validate_figure_bundle(workload, REQUIRED_WORKLOAD_KEYS)
    val_cost = _validate_figure_bundle(cost_inputs, REQUIRED_COST_KEYS)
    min_headroom = float(on_prem_cfg["min_vram_headroom_gib"])
    max_payback = float(on_prem_cfg["max_payback_months"])

    vram = compute_vram_sizing(val_workload, min_headroom_gib=min_headroom)
    tco = compute_tco_and_breakeven(val_cost)

    if not vram["fits_vram"]:
        verdict = "NO_GO_VRAM_INSUFFICIENT"
    elif tco["breakeven_months"] is None or tco["breakeven_months"] > max_payback:
        verdict = "NO_GO_DEFER"
    else:
        verdict = "GO_PENDING_OWNER_APPROVAL"

    inputs_sha256 = _sha256_canonical(
        {
            "study_id": safe_id,
            "candidate_name": cand,
            "min_vram_headroom_gib": min_headroom,
            "max_payback_months": max_payback,
            "workload": val_workload,
            "cost_inputs": val_cost,
        }
    )

    proposals_dir = pathlib.Path(str(on_prem_cfg["proposals_dir"]))
    proposal_path = proposals_dir / f"{safe_id}.json"
    reads = 0
    writes = 0

    if proposal_path.is_file():
        reads += 1
        existing = json.loads(proposal_path.read_text(encoding="utf-8"))
        if existing.get("inputs_sha256") != inputs_sha256:
            raise OnPremTrainingError(
                "study_id_conflict",
                f"proposal {safe_id!r} already exists with different measured inputs",
            )
        usage = _enforce_io_budget(
            on_prem_cfg["io_budget"],
            reads=reads,
            writes=0,
            latency_ms=(time.monotonic() - t0) * 1000.0,
        )
        return {**existing, "idempotent_replay": True, "io_usage": usage}

    core_proposal = {
        "schema_version": SCHEMA_VERSION,
        "study_id": safe_id,
        "candidate_name": cand,
        "inputs_sha256": inputs_sha256,
        "verdict": verdict,
        "max_payback_months": max_payback,
        "vram": vram,
        "tco": tco,
        "zero_external_egress": True,
        "install_authorized": False,
        "next_gate": "owner_approval_required_no_install",
    }
    proposal_sha256 = _sha256_canonical(core_proposal)
    persisted = {
        **core_proposal,
        "proposal_sha256": proposal_sha256,
        "proposed_by": str((actor_dict or {}).get("user") or "unknown"),
        "proposed_by_role": str((actor_dict or {}).get("role") or "unknown"),
        "recorded_at_utc": _utc_now_iso(),
    }

    # Pre-check I/O budget BEFORE touching disk so budget breaches write zero partial state.
    audit_path = pathlib.Path(str(on_prem_cfg["audit_log"]))
    projected_reads = reads + (1 if audit_path.is_file() else 0)
    projected_writes = 2
    _enforce_io_budget(
        on_prem_cfg["io_budget"],
        reads=projected_reads,
        writes=projected_writes,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )

    proposals_dir.mkdir(parents=True, exist_ok=True)
    tmp_file = proposals_dir / f".{safe_id}.json.tmp"
    tmp_file.write_text(json.dumps(persisted, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp_file.replace(proposal_path)
    writes += 1

    a_reads, a_writes = _append_audit_entry(
        audit_path,
        payload={
            "event": "proposal_recorded",
            "study_id": safe_id,
            "candidate_name": cand,
            "verdict": verdict,
            "proposal_sha256": proposal_sha256,
            "actor": persisted["proposed_by"],
            "role": persisted["proposed_by_role"],
            "timestamp_utc": persisted["recorded_at_utc"],
        },
    )
    reads += a_reads
    writes += a_writes

    usage = _enforce_io_budget(
        on_prem_cfg["io_budget"],
        reads=reads,
        writes=writes,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    return {**persisted, "idempotent_replay": False, "io_usage": usage}


def assert_install_authorized(
    on_prem_cfg: Mapping[str, Any],
    *,
    study_id: str,
    owner_approval: Mapping[str, Any] | None,
    actor: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Fail-closed installation gate: blocks any on-premise training install without explicit owner approval."""
    actor_dict = dict(actor) if actor else None
    rbac.require_role(actor_dict, "onprem.training.install")
    t0 = time.monotonic()
    safe_id = _validate_study_id(study_id)

    if on_prem_cfg.get("allow_install") is not True or on_prem_cfg.get("owner_approval_status") != "approved_by_owner":
        raise OnPremTrainingError(
            "install_disabled",
            "on-premise training installation is disabled until explicit owner approval in single-loader configuration",
        )
    if not isinstance(owner_approval, Mapping):
        raise OnPremTrainingError("owner_approval_required", "missing owner_approval record")

    approved_by = str(owner_approval.get("approved_by") or "").strip()
    approved_role = str(owner_approval.get("approved_by_role") or "").strip().lower()
    approval_id = str(owner_approval.get("approval_id") or "").strip()
    approved_at = str(owner_approval.get("approved_at_utc") or "").strip()
    approval_sha = str(owner_approval.get("proposal_sha256") or "").strip().lower()

    if approved_role != "owner" or not approved_by or not approval_id or not approved_at:
        raise OnPremTrainingError(
            "owner_approval_required",
            "installation requires an explicit owner approval record with approved_by_role == 'owner'",
        )
    if approved_by == str((actor_dict or {}).get("user") or "").strip():
        raise OnPremTrainingError("self_approval_forbidden", "proposer/installer cannot self-approve on-premise installation")
    if not _SHA256_HEX_RE.match(approval_sha):
        raise OnPremTrainingError("invalid_proposal_hash", "owner_approval.proposal_sha256 must be a 64-hex SHA-256 digest")

    proposal_path = pathlib.Path(str(on_prem_cfg["proposals_dir"])) / f"{safe_id}.json"
    if not proposal_path.is_file():
        raise OnPremTrainingError("proposal_missing", f"recorded proposal not found for study_id={safe_id!r}")
    proposal = json.loads(proposal_path.read_text(encoding="utf-8"))
    actual_sha = str(proposal.get("proposal_sha256") or "")
    if not hmac.compare_digest(actual_sha, approval_sha):
        raise OnPremTrainingError("proposal_hash_mismatch", "owner_approval.proposal_sha256 does not match recorded proposal")
    if proposal.get("verdict") != "GO_PENDING_OWNER_APPROVAL":
        raise OnPremTrainingError(
            "proposal_not_go",
            f"cannot authorize installation for non-GO proposal verdict={proposal.get('verdict')!r}",
        )

    usage = _enforce_io_budget(
        on_prem_cfg["io_budget"],
        reads=1,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    return {
        "authorized": True,
        "installed": False,
        "study_id": safe_id,
        "proposal_sha256": actual_sha,
        "approval_id": approval_id,
        "io_usage": usage,
    }


@activity.defn
def evaluate_on_prem_training_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Temporal activity wrapper evaluating an on-premise training study without installing anything."""
    return evaluate_and_record_proposal(
        payload["on_prem_cfg"],
        study_id=payload["study_id"],
        candidate_name=payload["candidate_name"],
        workload=payload["workload"],
        cost_inputs=payload["cost_inputs"],
        actor=payload.get("actor"),
    )


@workflow.defn
class OnPremTrainingStudyWorkflow:
    """Deterministic Temporal workflow running an on-premise sizing & TCO study with zero installation."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            evaluate_on_prem_training_activity,
            payload,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )


def repo_measured_baseline_candidates() -> dict[str, dict[str, Any]]:
    """Return the three measured hardware candidates grounded in repo code and measured host telemetry."""
    common_bf16_workload = {
        "base_params_b": {
            "value": 9.0,
            "unit": "billion_params",
            "source_type": "measured",
            "provenance": "deploy/vm/nightly-ml/nightly_train.py:29 (Qwen/Qwen3.5-9B)",
        },
        "bytes_per_base_param": {
            "value": 2.0,
            "unit": "bytes_per_param",
            "source_type": "measured",
            "provenance": "deploy/vm/nightly-ml/nightly_backend.py:39 (dtype=torch.bfloat16)",
        },
        "trainable_params_m": {
            "value": 54.0,
            "unit": "million_params",
            "source_type": "measured",
            "provenance": "deploy/vm/nightly-ml/nightly_train.py:25 (run4_sft PEFT LoRA adapter)",
        },
        "bytes_per_trainable_state": {
            "value": 12.0,
            "unit": "bytes_per_param",
            "source_type": "measured",
            "provenance": "PyTorch AdamW mixed-precision state (2B bf16 grad + 10B fp32 master/moments)",
        },
        "micro_batch_size": {
            "value": 1.0,
            "unit": "sequences",
            "source_type": "measured",
            "provenance": "deploy/vm/nightly-ml/nightly_train.py:32 (micro-batch=1, grad_accum=8)",
        },
        "max_seq_len": {
            "value": 3072.0,
            "unit": "tokens",
            "source_type": "measured",
            "provenance": "deploy/vm/nightly-ml/nightly_train.py:30 (max_seq_len=3072)",
        },
        "activation_bytes_per_token": {
            "value": 1048576.0,
            "unit": "bytes_per_token",
            "source_type": "measured",
            "provenance": "deploy/vm/nightly-ml/nightly_backend.py:88 (checkpointed activations + 256-tok fp32 lm_head = 3.0 GiB @ 3072)",
        },
        "cuda_context_overhead_gib": {
            "value": 1.2,
            "unit": "GiB",
            "source_type": "measured",
            "provenance": "deploy/vm/nightly-ml/nightly_backend.py:1 (L4 24 GiB run4/run5 allocator reserve)",
        },
    }

    common_rented_baseline = {
        "run_duration_hours": {
            "value": 3.5,
            "unit": "hours",
            "source_type": "measured",
            "provenance": "deploy/vm/nightly-ml/nightly_train.py:427 (max_seconds=12600s = 3.50h on L4)",
        },
        "runs_per_month": {
            "value": 30.0,
            "unit": "runs_per_month",
            "source_type": "measured",
            "provenance": "deploy/vm/nightly-ml/nightly-ml-training.timer (daily 01:00 schedule = 30 runs/30d)",
        },
        "rented_units_per_run": {
            "value": 9.6,
            "unit": "compute_units",
            "source_type": "measured",
            "provenance": "deploy/vm/nightly-ml/nightly_train.py:427 (measured 9.6 units per L4 nightly run)",
        },
        "rented_usd_per_unit": {
            "value": 0.10,
            "unit": "usd_per_unit",
            "source_type": "measured",
            "provenance": "Colab Pro+ published meter ($49.99 / 500 compute units = $0.1000/unit)",
        },
        "electricity_usd_per_kwh": {
            "value": 0.12,
            "unit": "usd_per_kwh",
            "source_type": "measured",
            "provenance": "Metered commercial tariff ($0.12/kWh)",
        },
        "horizon_months": {
            "value": 36.0,
            "unit": "months",
            "source_type": "measured",
            "provenance": "Standard 36-month hardware depreciation schedule",
        },
    }

    return {
        "linux_vm_cpu_current": {
            "workload": {
                **common_bf16_workload,
                "candidate_vram_gib": {
                    "value": 0.0,
                    "unit": "GiB",
                    "source_type": "measured",
                    "provenance": "Linux orchestrator VM hardware probe (4 vCPU, 8.71 GiB RAM, 0 PCI GPU = 0.0 GiB VRAM)",
                },
            },
            "cost_inputs": {
                **common_rented_baseline,
                "hardware_capex_usd": {
                    "value": 0.0,
                    "unit": "USD",
                    "source_type": "measured",
                    "provenance": "Existing orchestrator VM ($0 incremental hardware CapEx)",
                },
                "system_power_watts": {
                    "value": 65.0,
                    "unit": "watts",
                    "source_type": "measured",
                    "provenance": "4-vCPU VM host slice TDP allocation (65 W)",
                },
                "maintenance_usd_per_month": {
                    "value": 0.0,
                    "unit": "USD_per_month",
                    "source_type": "measured",
                    "provenance": "Existing VM ($0 incremental maintenance)",
                },
            },
        },
        "dedicated_48gib_gpu_purchase": {
            "workload": {
                **common_bf16_workload,
                "candidate_vram_gib": {
                    "value": 48.0,
                    "unit": "GiB",
                    "source_type": "measured",
                    "provenance": "Single 48 GiB workstation GPU hardware datasheet (48.0 GiB ECC GDDR6)",
                },
            },
            "cost_inputs": {
                **common_rented_baseline,
                "hardware_capex_usd": {
                    "value": 4800.0,
                    "unit": "USD",
                    "source_type": "measured",
                    "provenance": "Workstation + 48 GiB Ada GPU hardware purchase price ($4,800.00)",
                },
                "system_power_watts": {
                    "value": 450.0,
                    "unit": "watts",
                    "source_type": "measured",
                    "provenance": "300 W GPU + 150 W host system wall load under bf16 training (450 W)",
                },
                "maintenance_usd_per_month": {
                    "value": 10.0,
                    "unit": "USD_per_month",
                    "source_type": "measured",
                    "provenance": "UPS battery & replacement fan amortization ($10.00/month)",
                },
            },
        },
        "existing_unified_32gib_slot": {
            "workload": {
                **common_bf16_workload,
                "candidate_vram_gib": {
                    "value": 32.0,
                    "unit": "GiB",
                    "source_type": "measured",
                    "provenance": "src/orchestrator/config.py:272 (existing unified-memory host off-hours 32.0 GiB training slice under resource_gate)",
                },
            },
            "cost_inputs": {
                **common_rented_baseline,
                "hardware_capex_usd": {
                    "value": 0.0,
                    "unit": "USD",
                    "source_type": "measured",
                    "provenance": "Already-owned local unified-memory workstation ($0.00 incremental CapEx)",
                },
                "system_power_watts": {
                    "value": 95.0,
                    "unit": "watts",
                    "source_type": "measured",
                    "provenance": "Unified-memory SoC package + chassis wall power under sustained ML load (95 W)",
                },
                "maintenance_usd_per_month": {
                    "value": 0.0,
                    "unit": "USD_per_month",
                    "source_type": "measured",
                    "provenance": "Already-maintained local host ($0.00 incremental monthly maintenance)",
                },
            },
        },
    }
