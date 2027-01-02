"""ORCH-44 ([DM-SOV 10/14]): Federated LoRA aggregation simulation prototype.

Trace: ORCH-44 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-44
Gherkin: features/backlog/orch_44.feature

Simulation-only prototype for federated averaging (FedAvg) of low-rank LoRA adapters
across isolated country partitions using strictly synthetic records:
  1. Each simulated country partition stores private synthetic training records inside
     `<partition_dir>/private/synthetic_records.jsonl` and derives local LoRA matrices
     (`lora_a` and `lora_b`) within configured rank, element, and memory safety bounds.
  2. Only numerical adapter weights (`adapter_weights.json`) and an HMAC-SHA256-signed
     manifest (`adapter_manifest.json`) enter `<partition_dir>/outbound/`.
  3. Before combining any weights, the aggregator verifies partition boundary hygiene
     (zero extra files, zero raw-record keys or sentinel strings, finite numeric tensors
     only) and verifies the HMAC-SHA256 manifest signature + SHA-256 weight digest.
  4. Sample-weighted FedAvg reproduces the combined LoRA adapter deterministically,
     records a masked hash-chained local audit log within the zero-network I/O budget,
     and supports idempotent replay with zero duplicate writes.
"""

from __future__ import annotations

import datetime as dt
from datetime import timedelta
import hashlib
import hmac
import json
import math
import pathlib
import random
import re
import time
from typing import Any, Mapping, Sequence

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from ..mask import mask as _mask
    from ..temporal_memory_audit import iter_jsonl_lines, read_last_nonempty_line
    from . import rbac

MANIFEST_SCHEMA_VERSION = "federated-lora-manifest-v1"
RECEIPT_SCHEMA_VERSION = "federated-lora-aggregation-receipt-v1"
GENESIS_HASH = "0" * 64
MIN_SIGNING_KEY_BYTES = 16
ALLOWED_OUTBOUND_FILES = frozenset({"adapter_weights.json", "adapter_manifest.json"})
FORBIDDEN_RAW_RECORD_KEYS = frozenset(
    {
        "prompt",
        "completion",
        "text",
        "records",
        "raw_records",
        "synthetic_records",
        "examples",
        "messages",
        "transcript",
        "raw_data",
    }
)
_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class FederatedAggregationError(RuntimeError):
    """Fail-closed error raised on boundary leaks, unsigned/tampered manifests, shape mismatches, or safety breaches."""

    def __init__(self, reason_code: str, message: str | None = None) -> None:
        self.reason_code = str(reason_code)
        super().__init__(message or f"federated aggregation error ({self.reason_code})")


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(_canonical_bytes(obj)).hexdigest()


def _validate_run_id(run_id: str) -> str:
    val = str(run_id or "").strip()
    if not _SAFE_RUN_ID_RE.match(val) or ".." in val:
        raise FederatedAggregationError("invalid_run_id", f"unsafe or empty run_id: {run_id!r}")
    return val


def _validate_signing_key(signing_key: bytes) -> bytes:
    if not isinstance(signing_key, (bytes, bytearray)) or len(signing_key) < MIN_SIGNING_KEY_BYTES:
        raise FederatedAggregationError(
            "weak_signing_key",
            f"signing_key must be at least {MIN_SIGNING_KEY_BYTES} bytes",
        )
    return bytes(signing_key)


def _atomic_write_bytes(path: pathlib.Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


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
        raise FederatedAggregationError(
            "io_budget_exceeded",
            f"federated aggregation I/O budget exceeded: usage={usage} budget={dict(io_budget)}",
        )
    return usage


def _enforce_safety_flags(fed_cfg: Mapping[str, Any]) -> None:
    if not fed_cfg.get("enabled") or fed_cfg.get("simulation_only") is not True or fed_cfg.get("synthetic_data_only") is not True:
        raise FederatedAggregationError(
            "simulation_policy_disabled",
            "federated_aggregation requires enabled=True, simulation_only=True, and synthetic_data_only=True",
        )


def generate_synthetic_partition_records(
    *,
    country_partition: str,
    count: int = 32,
    seed: int = 42,
    private_sentinel: str = "SYNTH_PARTITION_LOCAL_ONLY",
    feature_dim: int = 6,
) -> list[dict[str, Any]]:
    """Generate deterministic synthetic-only training records for one simulated country partition."""
    part = str(country_partition or "").strip().upper()
    if not part or count < 1 or feature_dim < 2:
        raise FederatedAggregationError("invalid_synthetic_spec", "country_partition, count >= 1, and feature_dim >= 2 required")
    rng = random.Random(f"{part}:{seed}:{count}")
    records: list[dict[str, Any]] = []
    part_bias = (sum(ord(ch) for ch in part) % 17) * 0.05
    for idx in range(count):
        features = [round(rng.uniform(-1.0, 1.0) + part_bias, 6) for _ in range(feature_dim)]
        target_score = round(sum(features) / float(feature_dim), 6)
        records.append(
            {
                "record_id": f"synth-{part.lower()}-{idx:04d}",
                "country_partition": part,
                "simulation_only": True,
                "data_origin": "synthetic_only",
                "features": features,
                "target_score": target_score,
                "prompt": f"[{private_sentinel}] synthetic routing scenario #{idx} in partition {part}",
                "completion": f"[{private_sentinel}] synthetic decision action={target_score:.4f}",
            }
        )
    return records


def canonical_manifest_bytes(manifest: Mapping[str, Any]) -> bytes:
    core = {k: v for k, v in manifest.items() if k not in ("signature", "manifest_sha256")}
    return _canonical_bytes(core)


def sign_partition_manifest(manifest: Mapping[str, Any], *, signing_key: bytes) -> dict[str, Any]:
    """Attach deterministic `manifest_sha256` and HMAC-SHA256 `signature` to a partition adapter manifest."""
    key = _validate_signing_key(signing_key)
    payload = canonical_manifest_bytes(manifest)
    out = dict(manifest)
    out["manifest_sha256"] = hashlib.sha256(payload).hexdigest()
    out["signature"] = hmac.new(key, payload, hashlib.sha256).hexdigest()
    return out


def verify_partition_manifest(
    manifest: Mapping[str, Any],
    *,
    weights_bytes: bytes,
    signing_key: bytes,
    allowed_partitions: Sequence[str],
) -> dict[str, Any]:
    """Verify HMAC-SHA256 signature, synthetic/simulation flags, approved partition, and weights SHA-256."""
    key = _validate_signing_key(signing_key)
    if not isinstance(manifest, Mapping):
        raise FederatedAggregationError("invalid_manifest_shape", "adapter manifest must be a JSON object")
    if manifest.get("schema_version") != MANIFEST_SCHEMA_VERSION:
        raise FederatedAggregationError("invalid_manifest_schema", f"unexpected schema_version: {manifest.get('schema_version')!r}")
    if manifest.get("simulation_only") is not True or manifest.get("data_origin") != "synthetic_only":
        raise FederatedAggregationError(
            "non_synthetic_data_forbidden",
            "manifest must declare simulation_only=True and data_origin='synthetic_only'",
        )
    if manifest.get("raw_records_included") is not False:
        raise FederatedAggregationError(
            "raw_records_crossed_boundary",
            "manifest must attest raw_records_included=False",
        )
    part = str(manifest.get("country_partition") or "").strip().upper()
    if part not in set(allowed_partitions):
        raise FederatedAggregationError(
            "unapproved_country_partition",
            f"country_partition {part!r} is not in allowed_partitions {list(allowed_partitions)}",
        )
    sig = str(manifest.get("signature") or "").strip().lower()
    m_sha = str(manifest.get("manifest_sha256") or "").strip().lower()
    if not _SHA256_HEX_RE.match(sig) or not _SHA256_HEX_RE.match(m_sha):
        raise FederatedAggregationError("missing_manifest_signature", "manifest missing valid 64-hex signature or manifest_sha256")

    payload = canonical_manifest_bytes(manifest)
    expected_m_sha = hashlib.sha256(payload).hexdigest()
    expected_sig = hmac.new(key, payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig) or not hmac.compare_digest(m_sha, expected_m_sha):
        raise FederatedAggregationError("invalid_manifest_signature", f"HMAC-SHA256 signature verification failed for partition {part}")

    actual_weights_sha = hashlib.sha256(weights_bytes).hexdigest()
    declared_weights_sha = str(manifest.get("adapter_sha256") or "").strip().lower()
    if not _SHA256_HEX_RE.match(declared_weights_sha) or not hmac.compare_digest(actual_weights_sha, declared_weights_sha):
        raise FederatedAggregationError(
            "adapter_sha256_mismatch",
            f"adapter_weights.json SHA-256 mismatch for partition {part}: declared={declared_weights_sha} actual={actual_weights_sha}",
        )
    sample_count = manifest.get("sample_count")
    if type(sample_count) is not int or sample_count < 1:
        raise FederatedAggregationError("invalid_sample_count", "manifest sample_count must be integer >= 1")
    return dict(manifest)


def _scan_object_for_raw_records(obj: Any, *, forbidden_sentinels: Sequence[str]) -> None:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            key_norm = str(k).strip().lower()
            if key_norm in FORBIDDEN_RAW_RECORD_KEYS:
                raise FederatedAggregationError(
                    "raw_records_crossed_boundary",
                    f"forbidden raw-record field {k!r} detected in boundary payload",
                )
            for sent in forbidden_sentinels:
                if sent and sent in str(k):
                    raise FederatedAggregationError(
                        "raw_records_crossed_boundary",
                        "partition sentinel detected in boundary key",
                    )
            _scan_object_for_raw_records(v, forbidden_sentinels=forbidden_sentinels)
    elif isinstance(obj, list):
        for item in obj:
            _scan_object_for_raw_records(item, forbidden_sentinels=forbidden_sentinels)
    elif isinstance(obj, str):
        for sent in forbidden_sentinels:
            if sent and sent in obj:
                raise FederatedAggregationError(
                    "raw_records_crossed_boundary",
                    "partition-private sentinel string crossed boundary",
                )


def _validate_matrix_2d(matrix: Any, *, rows: int, cols: int, label: str) -> list[list[float]]:
    if not isinstance(matrix, list) or len(matrix) != rows:
        raise FederatedAggregationError("incompatible_adapter_spec", f"{label} expected {rows} rows")
    out: list[list[float]] = []
    for row in matrix:
        if not isinstance(row, list) or len(row) != cols:
            raise FederatedAggregationError("incompatible_adapter_spec", f"{label} expected {cols} cols")
        clean_row: list[float] = []
        for val in row:
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                raise FederatedAggregationError(
                    "raw_records_crossed_boundary",
                    f"{label} contains non-numeric or non-finite entry",
                )
            clean_row.append(float(val))
        out.append(clean_row)
    return out


def inspect_boundary_for_raw_records(
    outbound_dir: pathlib.Path,
    *,
    weights_obj: Mapping[str, Any],
    manifest_obj: Mapping[str, Any],
    forbidden_sentinels: Sequence[str] = (),
) -> dict[str, Any]:
    """Ensure only whitelisted adapter/manifest files and pure numeric LoRA tensors cross the partition boundary."""
    if not outbound_dir.is_dir():
        raise FederatedAggregationError("missing_outbound_dir", f"partition outbound dir does not exist: {outbound_dir}")
    present_files = {p.name for p in outbound_dir.iterdir() if not p.name.startswith(".")}
    extra_files = sorted(present_files - ALLOWED_OUTBOUND_FILES)
    missing_files = sorted(ALLOWED_OUTBOUND_FILES - present_files)
    if extra_files:
        raise FederatedAggregationError(
            "raw_records_crossed_boundary",
            f"unexpected file(s) in partition outbound boundary: {extra_files}",
        )
    if missing_files:
        raise FederatedAggregationError(
            "incomplete_outbound_bundle",
            f"missing required boundary file(s): {missing_files}",
        )
    for p in outbound_dir.iterdir():
        if p.is_dir():
            raise FederatedAggregationError(
                "raw_records_crossed_boundary",
                f"unexpected subdirectory {p.name!r} inside outbound boundary",
            )
    _scan_object_for_raw_records(weights_obj, forbidden_sentinels=forbidden_sentinels)
    _scan_object_for_raw_records(manifest_obj, forbidden_sentinels=forbidden_sentinels)
    return {"inspected_files": sorted(present_files), "raw_records_crossed": 0}


def simulate_local_partition_lora_export(
    fed_cfg: Mapping[str, Any],
    *,
    partition_dir: str | pathlib.Path,
    run_id: str,
    country_partition: str,
    synthetic_records: Sequence[Mapping[str, Any]],
    signing_key: bytes,
    actor: Mapping[str, Any] | None,
    base_model_id: str = "Qwen3.5-9B-Decision-Sim",
    target_modules: Sequence[str] = ("q_proj", "v_proj"),
    lora_rank: int = 4,
    in_features: int = 6,
    out_features: int = 4,
    lora_alpha: float = 8.0,
) -> dict[str, Any]:
    """Train/derive a simulated LoRA adapter strictly inside one partition and export signed numeric weights only."""
    rbac.require_role(dict(actor) if actor else None, "federated.aggregate.run")
    _enforce_safety_flags(fed_cfg)
    clean_run_id = _validate_run_id(run_id)
    _validate_signing_key(signing_key)

    part = str(country_partition or "").strip().upper()
    if part not in set(fed_cfg["allowed_partitions"]):
        raise FederatedAggregationError(
            "unapproved_country_partition",
            f"country_partition {part!r} not in allowed_partitions {fed_cfg['allowed_partitions']}",
        )
    if not synthetic_records or len(synthetic_records) > int(fed_cfg["max_synthetic_records_per_partition"]):
        raise FederatedAggregationError(
            "safety_limit_exceeded",
            f"synthetic_records count {len(synthetic_records)} outside 1..{fed_cfg['max_synthetic_records_per_partition']}",
        )
    if (
        lora_rank < 1
        or lora_rank > int(fed_cfg["max_lora_rank"])
        or in_features < 1
        or out_features < 1
        or not target_modules
    ):
        raise FederatedAggregationError(
            "safety_limit_exceeded",
            f"lora_rank={lora_rank} exceeds max_lora_rank={fed_cfg['max_lora_rank']} or invalid dimensions",
        )
    elements_per_mod = (lora_rank * in_features) + (out_features * lora_rank)
    total_elements = elements_per_mod * len(target_modules)
    estimated_bytes = total_elements * 16
    if total_elements > int(fed_cfg["max_tensor_elements"]) or estimated_bytes > int(fed_cfg["max_memory_bytes"]):
        raise FederatedAggregationError(
            "safety_limit_exceeded",
            f"tensor elements ({total_elements}) or memory ({estimated_bytes} B) exceeds safety limits",
        )

    # Verify every record is explicitly synthetic_only & simulation_only and matches this country partition
    feature_sums = [0.0] * in_features
    target_sum = 0.0
    for rec in synthetic_records:
        if (
            not isinstance(rec, Mapping)
            or rec.get("simulation_only") is not True
            or rec.get("data_origin") != "synthetic_only"
        ):
            raise FederatedAggregationError(
                "non_synthetic_data_forbidden",
                "every local partition record must carry simulation_only=True and data_origin='synthetic_only'",
            )
        if str(rec.get("country_partition") or "").strip().upper() != part:
            raise FederatedAggregationError(
                "cross_partition_record_rejected",
                f"record partition {rec.get('country_partition')!r} mismatches local partition {part!r}",
            )
        feats = list(rec.get("features") or [])
        if len(feats) < in_features:
            feats = (feats + [0.0] * in_features)[:in_features]
        for idx in range(in_features):
            feature_sums[idx] += float(feats[idx])
        target_sum += float(rec.get("target_score", 0.0))

    n_samples = len(synthetic_records)
    mean_feats = [val / float(n_samples) for val in feature_sums]
    mean_target = target_sum / float(n_samples)

    # Persist raw synthetic records strictly inside partition_dir/private/ (NEVER in outbound/)
    part_root = pathlib.Path(partition_dir)
    private_vault = part_root / "private" / "synthetic_records.jsonl"
    raw_lines = "".join(json.dumps(dict(r), sort_keys=True, ensure_ascii=False) + "\n" for r in synthetic_records)
    _atomic_write_bytes(private_vault, raw_lines.encode("utf-8"))

    # Derive deterministic numeric LoRA matrices from aggregate synthetic feature moments only
    modules_payload: dict[str, dict[str, list[list[float]]]] = {}
    for m_idx, mod_name in enumerate(target_modules):
        mod_scale = 1.0 + 0.15 * float(m_idx + 1)
        lora_a = [
            [
                round(mod_scale * (mean_feats[c_idx] + 0.05 * float(r_idx + 1)), 8)
                for c_idx in range(in_features)
            ]
            for r_idx in range(lora_rank)
        ]
        lora_b = [
            [
                round(mod_scale * (mean_target + 0.03 * float(o_idx + 1) - 0.02 * float(r_idx + 1)), 8)
                for r_idx in range(lora_rank)
            ]
            for o_idx in range(out_features)
        ]
        modules_payload[str(mod_name)] = {"lora_a": lora_a, "lora_b": lora_b}

    weights_obj: dict[str, Any] = {
        "base_model_id": str(base_model_id),
        "country_partition": part,
        "in_features": int(in_features),
        "lora_alpha": float(lora_alpha),
        "lora_rank": int(lora_rank),
        "modules": modules_payload,
        "out_features": int(out_features),
        "run_id": clean_run_id,
        "simulation_only": True,
        "target_modules": [str(m) for m in target_modules],
    }
    weights_bytes = _canonical_bytes(weights_obj)
    adapter_sha256 = hashlib.sha256(weights_bytes).hexdigest()

    actor_role = _mask(str((actor or {}).get("role") or "unknown"))
    unsigned_manifest: dict[str, Any] = {
        "adapter_sha256": adapter_sha256,
        "base_model_id": str(base_model_id),
        "country_partition": part,
        "data_origin": "synthetic_only",
        "in_features": int(in_features),
        "lora_alpha": float(lora_alpha),
        "lora_rank": int(lora_rank),
        "out_features": int(out_features),
        "raw_records_included": False,
        "run_id": clean_run_id,
        "sample_count": int(n_samples),
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "signed_by_role": actor_role,
        "simulation_only": True,
        "target_modules": [str(m) for m in target_modules],
    }
    signed_manifest = sign_partition_manifest(unsigned_manifest, signing_key=signing_key)
    manifest_bytes = _canonical_bytes(signed_manifest)

    outbound_dir = part_root / "outbound"
    weights_path = outbound_dir / "adapter_weights.json"
    manifest_path = outbound_dir / "adapter_manifest.json"
    _atomic_write_bytes(weights_path, weights_bytes)
    _atomic_write_bytes(manifest_path, manifest_bytes)

    inspect_boundary_for_raw_records(
        outbound_dir,
        weights_obj=weights_obj,
        manifest_obj=signed_manifest,
    )
    return {
        "country_partition": part,
        "outbound_dir": str(outbound_dir),
        "weights_path": str(weights_path),
        "manifest_path": str(manifest_path),
        "adapter_sha256": adapter_sha256,
        "manifest_sha256": signed_manifest["manifest_sha256"],
        "sample_count": n_samples,
    }


def _append_audit_entry(audit_path: pathlib.Path, *, payload: dict[str, Any]) -> tuple[int, int]:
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
        fh.write(_mask(json.dumps(full_entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False)) + "\n")
    return reads, 1


def verify_audit_chain(fed_cfg: Mapping[str, Any], *, actor: Mapping[str, Any] | None) -> dict[str, Any]:
    """Stream-verify the local federated aggregation hash-chained audit trail within I/O budget."""
    rbac.require_role(dict(actor) if actor else None, "federated.aggregate.read")
    t0 = time.monotonic()
    audit_path = pathlib.Path(str(fed_cfg["audit_log"]))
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
                raise FederatedAggregationError(
                    "audit_chain_tampered",
                    f"tampered federated aggregation audit log at entry {count + 1}",
                )
            expected_prev = actual_sha
            count += 1
    usage = _enforce_io_budget(
        fed_cfg["io_budget"],
        reads=reads,
        writes=0,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    return {"valid": True, "entries": count, "head_sha256": expected_prev, "io_usage": usage}


def aggregate_partition_bundles(
    fed_cfg: Mapping[str, Any],
    *,
    run_id: str,
    outbound_dirs: Sequence[str | pathlib.Path],
    signing_key: bytes,
    actor: Mapping[str, Any] | None,
    forbidden_sentinels: Sequence[str] = (),
) -> dict[str, Any]:
    """Verify signed manifests & partition boundaries first, then compute sample-weighted FedAvg LoRA weights."""
    rbac.require_role(dict(actor) if actor else None, "federated.aggregate.run")
    _enforce_safety_flags(fed_cfg)
    t0 = time.monotonic()
    clean_run_id = _validate_run_id(run_id)
    _validate_signing_key(signing_key)

    min_p = int(fed_cfg["min_partitions"])
    max_p = int(fed_cfg["max_partitions"])
    if not isinstance(outbound_dirs, Sequence) or not (min_p <= len(outbound_dirs) <= max_p):
        raise FederatedAggregationError(
            "insufficient_partitions",
            f"expected {min_p}..{max_p} partition outbound bundles, got {len(outbound_dirs) if isinstance(outbound_dirs, Sequence) else 0}",
        )

    reads = 0
    writes = 0
    seen_partitions: set[str] = set()
    verified_bundles: list[dict[str, Any]] = []
    reference_spec: tuple[Any, ...] | None = None

    for raw_dir in outbound_dirs:
        b_dir = pathlib.Path(raw_dir)
        manifest_file = b_dir / "adapter_manifest.json"
        weights_file = b_dir / "adapter_weights.json"
        if not b_dir.is_dir():
            raise FederatedAggregationError("missing_outbound_dir", f"missing outbound dir: {b_dir}")
        # First check directory file whitelist before reading arbitrary files
        present_files = {p.name for p in b_dir.iterdir() if not p.name.startswith(".")}
        if present_files - ALLOWED_OUTBOUND_FILES:
            raise FederatedAggregationError(
                "raw_records_crossed_boundary",
                f"unexpected file(s) in partition outbound boundary: {sorted(present_files - ALLOWED_OUTBOUND_FILES)}",
            )
        if ALLOWED_OUTBOUND_FILES - present_files:
            raise FederatedAggregationError(
                "incomplete_outbound_bundle",
                f"missing required boundary file(s): {sorted(ALLOWED_OUTBOUND_FILES - present_files)}",
            )

        manifest_bytes = manifest_file.read_bytes()
        weights_bytes = weights_file.read_bytes()
        reads += 2

        manifest_obj = json.loads(manifest_bytes.decode("utf-8"))
        weights_obj = json.loads(weights_bytes.decode("utf-8"))

        # 1) Signed manifest & digest verification BEFORE inspecting or averaging weights
        verified_manifest = verify_partition_manifest(
            manifest_obj,
            weights_bytes=weights_bytes,
            signing_key=signing_key,
            allowed_partitions=fed_cfg["allowed_partitions"],
        )

        # 2) Boundary raw-record & sentinel check
        inspect_boundary_for_raw_records(
            b_dir,
            weights_obj=weights_obj,
            manifest_obj=verified_manifest,
            forbidden_sentinels=forbidden_sentinels,
        )

        part = str(verified_manifest["country_partition"]).upper()
        if part in seen_partitions:
            raise FederatedAggregationError(
                "duplicate_country_partition",
                f"duplicate country partition {part!r} in aggregation round",
            )
        seen_partitions.add(part)

        lora_rank = int(verified_manifest["lora_rank"])
        in_features = int(verified_manifest["in_features"])
        out_features = int(verified_manifest["out_features"])
        lora_alpha = float(verified_manifest["lora_alpha"])
        base_model_id = str(verified_manifest["base_model_id"])
        target_modules = tuple(str(m) for m in verified_manifest["target_modules"])

        total_elements = ((lora_rank * in_features) + (out_features * lora_rank)) * len(target_modules)
        if (
            lora_rank > int(fed_cfg["max_lora_rank"])
            or total_elements > int(fed_cfg["max_tensor_elements"])
            or total_elements * 16 > int(fed_cfg["max_memory_bytes"])
        ):
            raise FederatedAggregationError(
                "safety_limit_exceeded",
                f"partition {part} adapter exceeds local safety limits",
            )

        spec = (base_model_id, lora_rank, lora_alpha, in_features, out_features, target_modules)
        if reference_spec is None:
            reference_spec = spec
        elif spec != reference_spec:
            raise FederatedAggregationError(
                "incompatible_adapter_spec",
                f"partition {part} spec {spec} mismatches reference spec {reference_spec}",
            )

        modules_raw = weights_obj.get("modules")
        if not isinstance(modules_raw, Mapping) or set(modules_raw.keys()) != set(target_modules):
            raise FederatedAggregationError("incompatible_adapter_spec", f"partition {part} modules mismatch target_modules")

        parsed_modules: dict[str, dict[str, list[list[float]]]] = {}
        for mod_name in target_modules:
            entry = modules_raw[mod_name]
            if not isinstance(entry, Mapping):
                raise FederatedAggregationError("incompatible_adapter_spec", f"module {mod_name} must be a mapping")
            parsed_modules[mod_name] = {
                "lora_a": _validate_matrix_2d(entry.get("lora_a"), rows=lora_rank, cols=in_features, label=f"{part}.{mod_name}.lora_a"),
                "lora_b": _validate_matrix_2d(entry.get("lora_b"), rows=out_features, cols=lora_rank, label=f"{part}.{mod_name}.lora_b"),
            }

        verified_bundles.append(
            {
                "country_partition": part,
                "sample_count": int(verified_manifest["sample_count"]),
                "manifest_sha256": str(verified_manifest["manifest_sha256"]),
                "adapter_sha256": str(verified_manifest["adapter_sha256"]),
                "modules": parsed_modules,
            }
        )

    assert reference_spec is not None
    base_model_id, lora_rank, lora_alpha, in_features, out_features, target_modules = reference_spec
    verified_bundles.sort(key=lambda b: b["country_partition"])
    total_samples = sum(b["sample_count"] for b in verified_bundles)
    weights_by_partition = {
        b["country_partition"]: round(b["sample_count"] / float(total_samples), 8)
        for b in verified_bundles
    }

    combined_modules: dict[str, dict[str, list[list[float]]]] = {}
    for mod_name in target_modules:
        comb_a = [[0.0 for _ in range(in_features)] for _ in range(lora_rank)]
        comb_b = [[0.0 for _ in range(lora_rank)] for _ in range(out_features)]
        for bundle in verified_bundles:
            w = bundle["sample_count"] / float(total_samples)
            mat_a = bundle["modules"][mod_name]["lora_a"]
            mat_b = bundle["modules"][mod_name]["lora_b"]
            for r_idx in range(lora_rank):
                for c_idx in range(in_features):
                    comb_a[r_idx][c_idx] += w * mat_a[r_idx][c_idx]
            for o_idx in range(out_features):
                for r_idx in range(lora_rank):
                    comb_b[o_idx][r_idx] += w * mat_b[o_idx][r_idx]
        combined_modules[mod_name] = {
            "lora_a": [[round(v, 10) for v in row] for row in comb_a],
            "lora_b": [[round(v, 10) for v in row] for row in comb_b],
        }

    combined_weights_obj = {
        "aggregation_algorithm": "FedAvg",
        "base_model_id": base_model_id,
        "in_features": in_features,
        "lora_alpha": lora_alpha,
        "lora_rank": lora_rank,
        "modules": combined_modules,
        "out_features": out_features,
        "partitions": [b["country_partition"] for b in verified_bundles],
        "run_id": clean_run_id,
        "simulation_only": True,
        "target_modules": list(target_modules),
        "total_samples": total_samples,
    }
    combined_weights_bytes = _canonical_bytes(combined_weights_obj)
    combined_sha256 = hashlib.sha256(combined_weights_bytes).hexdigest()

    run_out_dir = pathlib.Path(str(fed_cfg["runs_dir"])) / clean_run_id
    combined_weights_path = run_out_dir / "combined_adapter_weights.json"
    receipt_path = run_out_dir / "aggregation_receipt.json"

    partition_digests = {b["country_partition"]: b["manifest_sha256"] for b in verified_bundles}
    if receipt_path.is_file():
        reads += 1
        existing_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        if (
            existing_receipt.get("combined_adapter_sha256") == combined_sha256
            and existing_receipt.get("partition_manifest_sha256") == partition_digests
        ):
            usage = _enforce_io_budget(
                fed_cfg["io_budget"],
                reads=reads,
                writes=0,
                latency_ms=(time.monotonic() - t0) * 1000.0,
            )
            replay = dict(existing_receipt)
            replay["idempotent_replay"] = True
            replay["io_usage"] = usage
            return replay

    _atomic_write_bytes(combined_weights_path, combined_weights_bytes)
    writes += 1

    actor_role = _mask(str((actor or {}).get("role") or "unknown"))
    audit_reads, audit_writes = _append_audit_entry(
        pathlib.Path(str(fed_cfg["audit_log"])),
        payload={
            "actor_role": actor_role,
            "combined_adapter_sha256": combined_sha256,
            "event": "federated_lora_aggregation_completed",
            "partition_manifest_sha256": partition_digests,
            "partitions": [b["country_partition"] for b in verified_bundles],
            "raw_records_crossed": 0,
            "run_id": clean_run_id,
            "simulation_only": True,
            "timestamp_utc": _utc_now_iso(),
            "total_samples": total_samples,
        },
    )
    reads += audit_reads
    writes += audit_writes

    receipt_core: dict[str, Any] = {
        "boundary_check": {
            "manifests_verified": len(verified_bundles),
            "raw_records_crossed": 0,
        },
        "combined_adapter_sha256": combined_sha256,
        "combined_weights_path": str(combined_weights_path),
        "idempotent_replay": False,
        "partition_manifest_sha256": partition_digests,
        "partitions": [b["country_partition"] for b in verified_bundles],
        "receipt_path": str(receipt_path),
        "run_id": clean_run_id,
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "simulation_only": True,
        "status": "aggregated",
        "total_samples": total_samples,
        "weights_by_partition": weights_by_partition,
    }
    _atomic_write_bytes(receipt_path, _canonical_bytes(receipt_core))
    writes += 1

    usage = _enforce_io_budget(
        fed_cfg["io_budget"],
        reads=reads,
        writes=writes,
        latency_ms=(time.monotonic() - t0) * 1000.0,
    )
    receipt_core["io_usage"] = usage
    return receipt_core


@activity.defn(name="run_federated_aggregation_activity")
async def run_federated_aggregation_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Temporal activity executing verified local federated LoRA aggregation across partition bundles."""
    signing_key = bytes.fromhex(str(payload["signing_key_hex"]))
    return aggregate_partition_bundles(
        payload["fed_cfg"],
        run_id=str(payload["run_id"]),
        outbound_dirs=list(payload["outbound_dirs"]),
        signing_key=signing_key,
        actor=payload.get("actor"),
        forbidden_sentinels=tuple(payload.get("forbidden_sentinels") or ()),
    )


@workflow.defn(name="FederatedAggregationSimulationWorkflow")
class FederatedAggregationSimulationWorkflow:
    """Deterministic Temporal workflow orchestrating simulation-only federated LoRA averaging (ORCH-44)."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            run_federated_aggregation_activity,
            payload,
            start_to_close_timeout=timedelta(seconds=30),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )
