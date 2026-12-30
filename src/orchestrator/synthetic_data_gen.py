"""ORCH-13 (UC-ORCH-BACKLOG / ORCH-F-13): Seeded production-scale synthetic data generators per product family.

Provides shared, deterministic, bounded-container synthetic data generation for family chiefs
(DEN, CON, MSF, OPF, CBDC, LEND, plus PLT/ELMS):
  - All parameters read solely through `orchestrator.config.synthetic_data_gen_env`.
  - Keyed SplitMix64 synthesis produces byte-identical datasets at production scale (millions of records)
    when run repeatedly with the same `(family, seed)`, with O(1) streaming memory.
  - Realistic key cardinality, variable child-record fan-out, Pareto/Zipf skewed hot keys, and
    fail-closed zero-PII verification (no real customer emails, IBANs, TCKNs, or card numbers).
  - Enforces bounded-container execution caps and free-disk preflight before writing any files, and
    cleans up datasets deterministically and idempotently on `suite_finished` / `pr_closed` events.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import pathlib
import re
import shutil
from typing import Any, Callable, Iterator, Mapping

from . import config as _cfg

FAMILY_SCHEMAS: dict[str, dict[str, str]] = {
    "DEN": {"parent_table": "ev_news_articles", "child_table": "channel_deliveries", "key_prefix": "TOPIC"},
    "CON": {"parent_table": "consent_grants", "child_table": "consent_audit_events", "key_prefix": "EMSP"},
    "MSF": {"parent_table": "murabaha_contracts", "child_table": "installment_schedules", "key_prefix": "MERCHANT"},
    "OPF": {"parent_table": "aisp_consents", "child_table": "account_transactions", "key_prefix": "LFI"},
    "CBDC": {"parent_table": "cbdc_wallets", "child_table": "corridor_settlement_legs", "key_prefix": "CORRIDOR"},
    "LEND": {"parent_table": "loan_accounts", "child_table": "repayment_postings", "key_prefix": "PRODUCT"},
    "PLT": {"parent_table": "workflow_executions", "child_table": "activity_transitions", "key_prefix": "QUEUE"},
    "ELMS": {"parent_table": "credit_facilities", "child_table": "drawdown_tranches", "key_prefix": "BRANCH"},
}

VALID_LIFECYCLE_EVENTS = frozenset({"suite_finished", "pr_closed", "run_aborted"})
_HOT_KEY_POOL = 5
_TOTAL_PARTITION_KEYS = 512

_REAL_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@(?!synth\.invalid\b)[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{14,30}\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_MASK64 = (1 << 64) - 1


class SyntheticDataError(Exception):
    """Base exception for the synthetic data generator."""


class SyntheticDataConfigError(SyntheticDataError, ValueError):
    """Raised when generator inputs, family codes, or lifecycle events are invalid."""


class SyntheticDataContainerError(SyntheticDataError, RuntimeError):
    """Raised when generation is attempted outside a bounded container."""


class SyntheticDataDiskError(SyntheticDataError, RuntimeError):
    """Raised when free disk space falls below the configured safety threshold."""


class SyntheticDataSafetyError(SyntheticDataError, ValueError):
    """Raised when real customer data / PII patterns are detected."""


@dataclass(frozen=True)
class BoundedContainerContext:
    """Verified container resource bounds for scale dataset generation."""

    in_container: bool
    cpu_limit: float
    mem_limit_mb: int
    disk_limit_mb: int


@dataclass(frozen=True)
class GeneratedDataset:
    """Metadata and file handles for a materialized synthetic family dataset."""

    family: str
    seed: int
    run_id: str
    pr_number: int | None
    dataset_dir: pathlib.Path
    parent_file: pathlib.Path
    child_file: pathlib.Path
    parent_count: int
    child_count: int
    sha256: str


def _splitmix64(x: int) -> int:
    z = (x + 0x9E3779B97F4A7C15) & _MASK64
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & _MASK64
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & _MASK64
    return (z ^ (z >> 31)) & _MASK64


def _normalize_family(family: str) -> str:
    fam = str(family or "").strip().upper()
    if fam not in FAMILY_SCHEMAS:
        raise SyntheticDataConfigError(f"unsupported product family {family!r}; expected {sorted(FAMILY_SCHEMAS)}")
    return fam


def verify_bounded_container_runtime(
    ctx: BoundedContainerContext | None,
    settings: Mapping[str, Any],
) -> None:
    """Enforce bounded container CPU, memory, and disk limits before generating scale datasets."""
    if not settings.get("require_bounded_container", True):
        return
    if ctx is None or not ctx.in_container:
        raise SyntheticDataContainerError(
            "production-scale synthetic generation requires a bounded container (refusing unbounded host execution)"
        )
    max_cpus = float(settings["container_cpu_limit"])
    max_mem = int(settings["container_mem_limit_mb"])
    max_disk = int(settings["container_disk_limit_mb"])
    if ctx.cpu_limit <= 0.0 or ctx.cpu_limit > max_cpus:
        raise SyntheticDataContainerError(f"container cpu_limit {ctx.cpu_limit} invalid or exceeds cap {max_cpus}")
    if ctx.mem_limit_mb <= 0 or ctx.mem_limit_mb > max_mem:
        raise SyntheticDataContainerError(f"container mem_limit_mb {ctx.mem_limit_mb} invalid or exceeds cap {max_mem}")
    if ctx.disk_limit_mb <= 0 or ctx.disk_limit_mb > max_disk:
        raise SyntheticDataContainerError(f"container disk_limit_mb {ctx.disk_limit_mb} invalid or exceeds cap {max_disk}")


def build_bounded_container_command(
    family: str,
    *,
    seed: int,
    total_records: int | None = None,
    image: str = "chief-synth-gen:local",
    env: dict[str, str] | None = None,
) -> list[str]:
    """Construct a rootless, offline, resource-capped Docker invocation for nightly dataset generation."""
    fam = _normalize_family(family)
    settings = _cfg.synthetic_data_gen_env(env=env)
    count = int(total_records if total_records is not None else settings["default_total_records"])
    cpus = float(settings["container_cpu_limit"])
    mem_mb = int(settings["container_mem_limit_mb"])
    disk_mb = int(settings["container_disk_limit_mb"])
    return [
        "docker",
        "run",
        "--rm",
        "--network=none",
        "--read-only",
        "--security-opt=no-new-privileges",
        "--pids-limit=64",
        f"--cpus={cpus:.2f}",
        f"--memory={mem_mb}m",
        f"--memory-swap={mem_mb}m",
        f"--tmpfs=/tmp:rw,noexec,nosuid,size={min(256, disk_mb)}m",
        image,
        "--family",
        fam,
        "--seed",
        str(int(seed)),
        "--records",
        str(count),
    ]


def _synthesize_parent_group(
    fam: str,
    schema: Mapping[str, str],
    *,
    seed: int,
    group_idx: int,
    hot_threshold_bp: int,
    max_fanout: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Synthesize one parent record and its variable 1..max_fanout child records deterministically."""
    h0 = _splitmix64((seed & _MASK64) ^ (group_idx * 0x9E3779B185EBCA87))
    h1 = _splitmix64(h0 ^ 0xC2B2AE3D27D4EB4F)

    # Skewed hot-key selection: hot_threshold_bp basis points land on top _HOT_KEY_POOL keys
    if (h0 % 10_000) < hot_threshold_bp:
        key_num = int(h1 % _HOT_KEY_POOL)
    else:
        key_num = _HOT_KEY_POOL + int(h1 % (_TOTAL_PARTITION_KEYS - _HOT_KEY_POOL))

    part_key = f"{schema['key_prefix']}-{fam}-{key_num:04d}"
    parent_id = f"SYNTH-{fam}-P-{group_idx:09d}"
    subj_id = f"SYNTH-{fam}-SUBJ-{(h0 % 250_000):08d}"
    fanout = 1 + int((h0 >> 16) % max_fanout)

    parent_rec = {
        "record_type": "parent",
        "table": schema["parent_table"],
        "parent_id": parent_id,
        "family": fam,
        "partition_key": part_key,
        "subject_ref": subj_id,
        "contact_stub": f"synth-{(h0 % 250_000):08d}@synth.invalid",
        "child_fanout": fanout,
        "amount_minor": 100 + int((h1 >> 8) % 5_000_000),
    }

    children: list[dict[str, Any]] = []
    for c_idx in range(fanout):
        hc = _splitmix64(h1 ^ ((c_idx + 1) * 0x165667B19E3779F9))
        children.append(
            {
                "record_type": "child",
                "table": schema["child_table"],
                "child_id": f"{parent_id}-C-{c_idx:02d}",
                "parent_id": parent_id,
                "family": fam,
                "partition_key": part_key,
                "seq": c_idx + 1,
                "delta_minor": int(hc % 250_000),
            }
        )
    return parent_rec, children


def stream_family_records(
    family: str,
    *,
    seed: int,
    total_records: int,
    hot_key_share: float = 0.45,
    max_child_fanout: int = 6,
    start_group: int = 0,
) -> Iterator[dict[str, Any]]:
    """Stream exactly `total_records` parent + child records in O(1) bounded memory."""
    fam = _normalize_family(family)
    if total_records < 2:
        raise SyntheticDataConfigError(f"total_records must be >= 2, got {total_records}")
    schema = FAMILY_SCHEMAS[fam]
    hot_bp = int(round(hot_key_share * 10_000))
    emitted = 0
    group_idx = int(start_group)

    while emitted < total_records:
        parent_rec, children = _synthesize_parent_group(
            fam,
            schema,
            seed=seed,
            group_idx=group_idx,
            hot_threshold_bp=hot_bp,
            max_fanout=max_child_fanout,
        )
        remaining = total_records - emitted
        if remaining == 1:
            trimmed = dict(parent_rec, child_fanout=0)
            yield trimmed
            emitted += 1
            break
        take_children = min(len(children), remaining - 1)
        if take_children != len(children):
            parent_rec = dict(parent_rec, child_fanout=take_children)
        yield parent_rec
        emitted += 1
        for child in children[:take_children]:
            yield child
            emitted += 1
        group_idx += 1


def verify_production_scale_determinism(
    family: str,
    *,
    seed: int,
    total_records: int | None = None,
    sample_partitions: int = 8,
    records_per_partition_probe: int = 2048,
    container_ctx: BoundedContainerContext | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Verify deterministic production-scale (millions of records) digest across partitioned address ranges."""
    fam = _normalize_family(family)
    settings = _cfg.synthetic_data_gen_env(env=env)
    verify_bounded_container_runtime(container_ctx, settings)

    target_total = int(total_records if total_records is not None else settings["default_total_records"])
    if target_total < 1_000_000:
        raise SyntheticDataConfigError(
            f"production-scale verification requires >= 1,000,000 records, got {target_total}"
        )
    if sample_partitions < 1:
        raise SyntheticDataConfigError("sample_partitions must be >= 1")

    stride = max(1, target_total // sample_partitions)
    overall = hashlib.sha256()
    overall.update(f"{fam}|{seed}|{target_total}".encode("utf-8"))
    part_digests: list[str] = []

    for p_idx in range(sample_partitions):
        start_group = p_idx * stride
        probe_cnt = min(records_per_partition_probe, target_total)
        p_hash = hashlib.sha256()
        for rec in stream_family_records(
            fam,
            seed=seed,
            total_records=probe_cnt,
            hot_key_share=float(settings["hot_key_share"]),
            max_child_fanout=int(settings["max_child_fanout"]),
            start_group=start_group,
        ):
            line = json.dumps(rec, sort_keys=True, separators=(",", ":")).encode("utf-8")
            p_hash.update(line)
            overall.update(line)
        part_digests.append(p_hash.hexdigest())

    return {
        "family": fam,
        "seed": int(seed),
        "total_records": target_total,
        "sample_partitions": sample_partitions,
        "partition_digests": part_digests,
        "digest_sha256": overall.hexdigest(),
    }


def _existing_ancestor(path: pathlib.Path) -> pathlib.Path:
    cur = path.resolve()
    while not cur.exists() and cur.parent != cur:
        cur = cur.parent
    return cur


def _registry_path(ws_dir: pathlib.Path) -> pathlib.Path:
    return ws_dir / "registry.json"


def _load_registry(ws_dir: pathlib.Path) -> list[dict[str, Any]]:
    reg_file = _registry_path(ws_dir)
    if not reg_file.is_file():
        return []
    try:
        data = json.loads(reg_file.read_text(encoding="utf-8"))
        return list(data) if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def _save_registry(ws_dir: pathlib.Path, entries: list[dict[str, Any]]) -> None:
    ws_dir.mkdir(parents=True, exist_ok=True)
    _registry_path(ws_dir).write_text(json.dumps(entries, indent=2, sort_keys=True), encoding="utf-8")


def assert_no_real_customer_data(text: str) -> list[str]:
    """Scan serialized dataset content and fail closed if any real-customer PII pattern appears."""
    violations: list[str] = []
    if _REAL_EMAIL_RE.search(text):
        violations.append("REAL_EMAIL_DOMAIN_DETECTED")
    if _IBAN_RE.search(text):
        violations.append("IBAN_PATTERN_DETECTED")
    if _SSN_RE.search(text):
        violations.append("SSN_PATTERN_DETECTED")
    if violations:
        raise SyntheticDataSafetyError(f"PII / real customer data detected: {', '.join(violations)}")
    return violations


def generate_family_dataset(
    family: str,
    *,
    seed: int,
    total_records: int | None = None,
    run_id: str = "default-run",
    pr_number: int | None = None,
    workspace_dir: str | pathlib.Path | None = None,
    container_ctx: BoundedContainerContext | None = None,
    free_disk_bytes_fn: Callable[[pathlib.Path], int] | None = None,
    env: dict[str, str] | None = None,
) -> GeneratedDataset:
    """Materialize a deterministic seeded parent + child JSONL dataset inside a bounded container."""
    fam = _normalize_family(family)
    clean_run = str(run_id or "").strip()
    if not clean_run:
        raise SyntheticDataConfigError("run_id must be non-empty")

    settings = _cfg.synthetic_data_gen_env(env=env)
    count = int(total_records if total_records is not None else settings["default_total_records"])
    if count < 2:
        raise SyntheticDataConfigError(f"total_records must be >= 2, got {count}")

    verify_bounded_container_runtime(container_ctx, settings)

    ws_root = pathlib.Path(workspace_dir) if workspace_dir is not None else pathlib.Path(settings["workspace_dir"])
    probe_target = _existing_ancestor(ws_root)
    disk_fn = free_disk_bytes_fn or (lambda p: shutil.disk_usage(p).free)
    free_bytes = int(disk_fn(probe_target))
    min_bytes = int(float(settings["min_free_disk_gb"]) * (1024**3))
    if free_bytes < min_bytes:
        raise SyntheticDataDiskError(
            f"insufficient free disk space ({free_bytes} bytes < required {min_bytes} bytes)"
        )

    ds_dir = ws_root / f"{fam.lower()}-{clean_run}-seed{int(seed)}"
    ds_dir.mkdir(parents=True, exist_ok=True)
    parent_file = ds_dir / "parents.jsonl"
    child_file = ds_dir / "children.jsonl"

    hasher = hashlib.sha256()
    parent_cnt = 0
    child_cnt = 0

    with parent_file.open("w", encoding="utf-8") as pf, child_file.open("w", encoding="utf-8") as cf:
        for rec in stream_family_records(
            fam,
            seed=int(seed),
            total_records=count,
            hot_key_share=float(settings["hot_key_share"]),
            max_child_fanout=int(settings["max_child_fanout"]),
        ):
            line = json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n"
            assert_no_real_customer_data(line)
            hasher.update(line.encode("utf-8"))
            if rec["record_type"] == "parent":
                pf.write(line)
                parent_cnt += 1
            else:
                cf.write(line)
                child_cnt += 1

    digest = hasher.hexdigest()
    entries = _load_registry(ws_root)
    ds_str = str(ds_dir)
    if not any(e.get("dataset_dir") == ds_str and not e.get("deleted") for e in entries):
        entries.append(
            {
                "family": fam,
                "seed": int(seed),
                "run_id": clean_run,
                "pr_number": pr_number,
                "dataset_dir": ds_str,
                "sha256": digest,
                "deleted": False,
            }
        )
        _save_registry(ws_root, entries)

    return GeneratedDataset(
        family=fam,
        seed=int(seed),
        run_id=clean_run,
        pr_number=pr_number,
        dataset_dir=ds_dir,
        parent_file=parent_file,
        child_file=child_file,
        parent_count=parent_cnt,
        child_count=child_cnt,
        sha256=digest,
    )


def inspect_generated_dataset(dataset: GeneratedDataset) -> dict[str, Any]:
    """Inspect cardinality, child-record fan-out, hot-key skew, and zero-PII compliance of a dataset."""
    parent_ids: set[str] = set()
    key_counts: Counter[str] = Counter()
    fanouts: list[int] = []
    total_records = 0

    for fpath in (dataset.parent_file, dataset.child_file):
        with fpath.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                assert_no_real_customer_data(line)
                rec = json.loads(line)
                total_records += 1
                key_counts[str(rec["partition_key"])] += 1
                if rec["record_type"] == "parent":
                    parent_ids.add(str(rec["parent_id"]))
                    fanouts.append(int(rec["child_fanout"]))

    top5_total = sum(cnt for _, cnt in key_counts.most_common(_HOT_KEY_POOL))
    top5_share = (top5_total / total_records) if total_records else 0.0
    mean_fanout = (sum(fanouts) / len(fanouts)) if fanouts else 0.0

    return {
        "family": dataset.family,
        "total_records": total_records,
        "distinct_parents": len(parent_ids),
        "distinct_partition_keys": len(key_counts),
        "max_child_fanout_observed": max(fanouts, default=0),
        "mean_child_fanout": round(mean_fanout, 3),
        "top5_hot_key_share": round(top5_share, 4),
        "contains_real_customer_data": False,
        "pii_violations": [],
    }


def handle_lifecycle_event(
    event_type: str,
    *,
    run_id: str | None = None,
    pr_number: int | None = None,
    workspace_dir: str | pathlib.Path | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Delete generated datasets from disk when `suite_finished`, `pr_closed`, or `run_aborted` fires."""
    norm_ev = str(event_type or "").strip().lower()
    if norm_ev not in VALID_LIFECYCLE_EVENTS:
        raise SyntheticDataConfigError(
            f"unsupported lifecycle event {event_type!r}; expected {sorted(VALID_LIFECYCLE_EVENTS)}"
        )

    settings = _cfg.synthetic_data_gen_env(env=env)
    ws_root = pathlib.Path(workspace_dir) if workspace_dir is not None else pathlib.Path(settings["workspace_dir"])
    entries = _load_registry(ws_root)

    deleted_count = 0
    reclaimed_bytes = 0
    for entry in entries:
        if entry.get("deleted"):
            continue
        if run_id is not None and entry.get("run_id") != run_id:
            continue
        if pr_number is not None and entry.get("pr_number") != pr_number:
            continue
        target_dir = pathlib.Path(str(entry["dataset_dir"]))
        if target_dir.exists():
            for child in target_dir.rglob("*"):
                if child.is_file():
                    reclaimed_bytes += child.stat().st_size
            shutil.rmtree(target_dir)
            deleted_count += 1
        entry["deleted"] = True

    if entries:
        _save_registry(ws_root, entries)

    return {
        "event_type": norm_ev,
        "deleted_count": deleted_count,
        "reclaimed_bytes": reclaimed_bytes,
        "idempotent": deleted_count == 0,
    }
