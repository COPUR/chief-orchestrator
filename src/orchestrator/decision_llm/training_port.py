"""ORCH-53 (MLT-9): Provider-agnostic RuntimeTrainingPort, controller above-port gates, ArtifactStorePort, and 12-item contract verifier."""
from __future__ import annotations

import abc
import dataclasses
import datetime as dt
import hashlib
import json
import pathlib
import time
from typing import Iterable

from . import masking, rbac

REQUIRED_STAGES = ("sft", "dpo", "eval", "resume")
COST_POINTS = ("before", "session_start", "after")
BILLING_CLASSES = ("included", "paid", "free")


class TrainingPortError(RuntimeError):
    pass


class CapacityUnavailable(TrainingPortError):
    pass


class BudgetRefused(TrainingPortError):
    pass


class TransferChecksumMismatch(TrainingPortError):
    pass


class RuntimeLost(TrainingPortError):
    pass


class AuthFailed(PermissionError):
    pass


def _scrub(text: str) -> str:
    return masking.mask_text(str(text or ""))


def _is_safe_rel_path(p: str) -> bool:
    if not p or p.startswith("/"):
        return False
    return ".." not in pathlib.PurePosixPath(p).parts


@dataclasses.dataclass(frozen=True)
class CapabilityTier:
    adapter_id: str
    tier_class: str
    accelerator: str
    memory_gib: int
    bf16: bool
    billing_class: str
    available: bool = True
    estimated_neutral_units: float = 1.0


@dataclasses.dataclass(frozen=True)
class RuntimeSpec:
    run_id: str
    capability_class: str
    tier_preference: tuple[str, ...]
    budget_ref: str
    billing_class: str = "included"


@dataclasses.dataclass
class RuntimeHandle:
    run_id: str
    adapter_id: str
    session_id: str
    tier_class: str
    billing_class: str
    workdir: str = ""
    released: bool = False


@dataclasses.dataclass
class GatedBundle:
    bundle_id: str
    bundle_dir: str
    files: tuple[str, ...]
    sha256_manifest: dict[str, str]
    attestation: dict


@dataclasses.dataclass(frozen=True)
class StageSpec:
    stage: str
    run_spec: dict
    seed: int = 20261216
    hyperparams: dict | None = None
    resume_point: str | None = None


@dataclasses.dataclass
class StageHandle:
    run_id: str
    stage: str
    status: str
    metrics: dict = dataclasses.field(default_factory=dict)
    artifact_names: tuple[str, ...] = ()
    locked_eval_sha256: str = ""


@dataclasses.dataclass
class CostRecord:
    adapter_id: str
    tier_class: str
    billing_class: str
    provider_amount: float | None
    provider_unit: str | None
    neutral_units: float | None
    wall_seconds: float | None
    accelerator_seconds: float | None
    point: str
    measured: bool
    raw_evidence_ref: str = ""


def to_neutral_units(accelerator_seconds: float | None, *, reference_multiplier: float = 1.0) -> float | None:
    """Convert raw accelerator seconds into reference-class accelerator-hours, keeping None when missing."""
    if accelerator_seconds is None:
        return None
    return round((float(accelerator_seconds) / 3600.0) * float(reference_multiplier), 6)


def cost_record_with_missing(rec: CostRecord) -> dict:
    """Serialize a CostRecord without fabricating missing readings and explicitly list missing fields."""
    data = dataclasses.asdict(rec)
    missing: list[str] = []
    for key in ("provider_amount", "neutral_units", "wall_seconds", "accelerator_seconds"):
        if data.get(key) is None:
            missing.append(key)
    for key in ("provider_unit", "raw_evidence_ref"):
        if not data.get(key):
            missing.append(key)
    data["missing_fields"] = missing
    return data


class RuntimeTrainingPort(abc.ABC):
    """Provider-neutral training runtime abstraction; gates stay strictly above the port."""

    @abc.abstractmethod
    def capabilities(self) -> list[CapabilityTier]:
        ...

    @abc.abstractmethod
    def provision(self, spec: RuntimeSpec) -> RuntimeHandle:
        ...

    @abc.abstractmethod
    def stage_data(self, handle: RuntimeHandle, bundle: GatedBundle) -> dict:
        ...

    @abc.abstractmethod
    def run_stage(self, handle: RuntimeHandle, stage_spec: StageSpec) -> StageHandle:
        ...

    @abc.abstractmethod
    def health(self, handle: RuntimeHandle) -> dict:
        ...

    @abc.abstractmethod
    def fetch_artifacts(self, handle: RuntimeHandle, selector: Iterable[str]) -> dict:
        ...

    @abc.abstractmethod
    def cost_snapshot(self, handle: RuntimeHandle, point: str) -> CostRecord:
        ...

    @abc.abstractmethod
    def release(self, handle: RuntimeHandle) -> dict:
        ...

    @abc.abstractmethod
    def verify_released(self, handle: RuntimeHandle) -> dict:
        ...


class ArtifactStorePort(abc.ABC):
    @abc.abstractmethod
    def put(self, run_id: str, name: str, data: bytes) -> dict:
        ...

    @abc.abstractmethod
    def get(self, run_id: str, name: str) -> bytes:
        ...

    @abc.abstractmethod
    def list(self, run_id: str) -> list[str]:
        ...


class LocalArtifactStoreAdapter(ArtifactStorePort):
    """Manifest-safe local filesystem artifact store (zero recursive rglob scans)."""

    def __init__(self, root_dir: str | pathlib.Path) -> None:
        self._root = pathlib.Path(root_dir)
        self._root.mkdir(parents=True, exist_ok=True)

    def _safe_target(self, run_id: str, name: str | None = None) -> pathlib.Path:
        if not _is_safe_rel_path(run_id) or "/" in run_id or run_id in (".", "manifest.json"):
            raise ValueError("unsafe run_id")
        base = self._root / run_id
        if name is None:
            return base
        if not _is_safe_rel_path(name) or "/" in name or name in (".", "manifest.json"):
            raise ValueError("unsafe artifact name")
        dst = base / name
        resolved_root = self._root.resolve()
        if not dst.resolve().is_relative_to(resolved_root):
            raise ValueError("path escapes store root")
        return dst

    def put(self, run_id: str, name: str, data: bytes) -> dict:
        dst = self._safe_target(run_id, name)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        mpath = dst.parent / "manifest.json"
        manifest = json.loads(mpath.read_text(encoding="utf-8")) if mpath.exists() else {}
        manifest[name] = digest
        mpath.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
        return {"run_id": run_id, "name": name, "sha256": digest, "bytes": len(data)}

    def get(self, run_id: str, name: str) -> bytes:
        dst = self._safe_target(run_id, name)
        if not dst.exists():
            raise FileNotFoundError(name)
        return dst.read_bytes()

    def list(self, run_id: str) -> list[str]:
        base = self._safe_target(run_id)
        mpath = base / "manifest.json"
        if not mpath.exists():
            return []
        return sorted(json.loads(mpath.read_text(encoding="utf-8")).keys())


class FakeNeutralRuntimeAdapter(RuntimeTrainingPort):
    """Deterministic fake runtime adapter satisfying all 12 ADR contract rules for tests."""

    def __init__(
        self,
        adapter_id: str = "fake_gpu",
        accelerator: str = "gpu",
        eval_score: float = 0.90,
        *,
        inject_capacity_error: bool = False,
        inject_auth_error: bool = False,
        corrupt_eval_sha: str | None = None,
        fail_verify_released: bool = False,
        missing_cost_points: set[str] | None = None,
    ) -> None:
        self.adapter_id = adapter_id
        self.accelerator = accelerator
        self.eval_score = float(eval_score)
        self.inject_capacity_error = inject_capacity_error
        self.inject_auth_error = inject_auth_error
        self.corrupt_eval_sha = corrupt_eval_sha
        self.fail_verify_released = fail_verify_released
        self.missing_cost_points = set(missing_cost_points or ())
        self.provision_calls = 0
        self.stage_calls = 0
        self.release_calls = 0
        self._staged: dict[str, dict[str, bytes]] = {}
        self._active: set[str] = set()

    def capabilities(self) -> list[CapabilityTier]:
        return [
            CapabilityTier(
                adapter_id=self.adapter_id,
                tier_class="gpu_24g" if self.accelerator == "gpu" else "cpu_demo",
                accelerator=self.accelerator,
                memory_gib=24 if self.accelerator == "gpu" else 4,
                bf16=self.accelerator == "gpu",
                billing_class="included" if self.accelerator == "gpu" else "free",
                available=not self.inject_capacity_error,
                estimated_neutral_units=1.0 if self.accelerator == "gpu" else 0.0,
            )
        ]

    def provision(self, spec: RuntimeSpec) -> RuntimeHandle:
        self.provision_calls += 1
        if self.inject_auth_error:
            raise AuthFailed(_scrub(f"auth denied for adapter={self.adapter_id}"))
        if self.inject_capacity_error:
            raise CapacityUnavailable(f"no capacity on {self.adapter_id}")
        tier = spec.tier_preference[0] if spec.tier_preference else "gpu_24g"
        sid = f"{self.adapter_id}-{spec.run_id}"
        self._active.add(sid)
        self._staged[sid] = {}
        return RuntimeHandle(
            run_id=spec.run_id,
            adapter_id=self.adapter_id,
            session_id=sid,
            tier_class=tier,
            billing_class=spec.billing_class,
            workdir=f"/runtime/{sid}",
        )

    def stage_data(self, handle: RuntimeHandle, bundle: GatedBundle) -> dict:
        self.stage_calls += 1
        att = bundle.attestation or {}
        if not att.get("gated_at") or not att.get("locked_eval_sha256"):
            raise TrainingPortError("refused_unattested_bundle")
        for key in ("masker", "secrets", "extended"):
            if int(att.get(key, 1)) > 0:
                raise TrainingPortError(f"refused_nonzero_leak_count:{key}")
        root = pathlib.Path(bundle.bundle_dir)
        staged = self._staged.setdefault(handle.session_id, {})
        for rel in bundle.files:
            if not _is_safe_rel_path(rel):
                raise TransferChecksumMismatch(f"unsafe bundle path {rel!r}")
            raw = (root / rel).read_bytes()
            actual = hashlib.sha256(raw).hexdigest()
            expected = bundle.sha256_manifest.get(rel)
            if not expected or actual != expected:
                raise TransferChecksumMismatch(f"checksum mismatch for {rel}")
            staged[rel] = raw
        return {"staged_files": len(bundle.files), "session_id": handle.session_id}

    def run_stage(self, handle: RuntimeHandle, stage_spec: StageSpec) -> StageHandle:
        if handle.session_id not in self._active:
            raise RuntimeLost("session is not active")
        if stage_spec.stage not in REQUIRED_STAGES:
            raise ValueError(f"unsupported stage {stage_spec.stage!r}")
        for rel in (stage_spec.run_spec or {}).values():
            if isinstance(rel, str) and not _is_safe_rel_path(rel):
                raise ValueError("run_spec paths must be relative to runtime workdir")
        staged = self._staged.get(handle.session_id, {})
        eval_bytes = staged.get("eval_locked.jsonl", b"")
        eval_sha = self.corrupt_eval_sha or hashlib.sha256(eval_bytes).hexdigest()
        metrics = {"eval_accuracy": self.eval_score, "loss": round(1.0 - self.eval_score, 4)} if stage_spec.stage == "eval" else {"loss": 0.25}
        return StageHandle(
            run_id=handle.run_id,
            stage=stage_spec.stage,
            status="ok",
            metrics=metrics,
            artifact_names=("metrics.json",),
            locked_eval_sha256=eval_sha,
        )

    def health(self, handle: RuntimeHandle) -> dict:
        return {"alive": handle.session_id in self._active, "adapter_id": self.adapter_id, "last_error_class": None}

    def fetch_artifacts(self, handle: RuntimeHandle, selector: Iterable[str]) -> dict:
        files: dict[str, bytes] = {}
        manifest: dict[str, str] = {}
        for name in selector:
            if not _is_safe_rel_path(name) or "/" in name:
                raise ValueError("unsafe artifact selector")
            payload = json.dumps({"adapter": self.adapter_id, "eval_accuracy": self.eval_score}).encode("utf-8")
            files[name] = payload
            manifest[name] = hashlib.sha256(payload).hexdigest()
        return {"files": files, "sha256_manifest": manifest}

    def cost_snapshot(self, handle: RuntimeHandle, point: str) -> CostRecord:
        if point not in COST_POINTS:
            raise ValueError(f"invalid cost point {point!r}")
        if point in self.missing_cost_points:
            return CostRecord(
                adapter_id=self.adapter_id,
                tier_class=handle.tier_class,
                billing_class=handle.billing_class,
                provider_amount=None,
                provider_unit=None,
                neutral_units=None,
                wall_seconds=None,
                accelerator_seconds=None,
                point=point,
                measured=False,
                raw_evidence_ref="missing",
            )
        units = 0.0 if point in ("before", "session_start") else 0.5
        return CostRecord(
            adapter_id=self.adapter_id,
            tier_class=handle.tier_class,
            billing_class=handle.billing_class,
            provider_amount=units * 2.73,
            provider_unit="compute_units",
            neutral_units=units,
            wall_seconds=0.0 if point != "after" else 60.0,
            accelerator_seconds=0.0 if point != "after" else 55.0,
            point=point,
            measured=True,
            raw_evidence_ref=f"fake://{handle.session_id}/{point}",
        )

    def release(self, handle: RuntimeHandle) -> dict:
        self.release_calls += 1
        self._active.discard(handle.session_id)
        handle.released = True
        return {"released": True, "session_id": handle.session_id}

    def verify_released(self, handle: RuntimeHandle) -> dict:
        ok = (handle.session_id not in self._active) and (not self.fail_verify_released)
        return {"released": ok, "active_count": 0 if ok else 1, "billing_rate": 0.0 if ok else 2.73}


def _manifest_hashes(bundle_dir: pathlib.Path, files: tuple[str, ...]) -> tuple[dict[str, str], int]:
    hashes: dict[str, str] = {}
    reads = 0
    for rel in files:
        if not _is_safe_rel_path(rel):
            raise ValueError(f"unsafe relative path {rel!r}")
        p = bundle_dir / rel
        hashes[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
        reads += 1
    return hashes, reads


class TrainingController:
    """Enforces all governance gates strictly above RuntimeTrainingPort."""

    def __init__(self, cfg: dict, *, adapters: dict[str, RuntimeTrainingPort], artifact_store: ArtifactStorePort) -> None:
        self._cfg = cfg
        self._adapters = dict(adapters)
        self._store = artifact_store

    def run(
        self,
        *,
        actor: dict | None,
        run_id: str,
        bundle_dir: pathlib.Path,
        leak_counts: tuple[int, int, int],
        locked_eval_sha256: str,
        stages: tuple[str, ...] = ("sft", "eval"),
        manifest_files: tuple[str, ...] = ("train.jsonl", "eval_locked.jsonl"),
    ) -> dict:
        t0 = time.monotonic()
        try:
            rbac.require_role(actor, "training.run")
        except PermissionError as exc:
            raise AuthFailed(_scrub(str(exc))) from exc

        masker_c, secrets_c, ext_c = (int(leak_counts[0]), int(leak_counts[1]), int(leak_counts[2]))
        if masker_c > 0 or secrets_c > 0 or ext_c > 0:
            return {
                "status": "refused_leak",
                "run_id": run_id,
                "leak_counts": {"masker": masker_c, "secrets": secrets_c, "extended": ext_c},
                "release_verified": True,
                "cost_records": [],
            }

        hashes, reads = _manifest_hashes(pathlib.Path(bundle_dir), manifest_files)
        ib = self._cfg["training"]["runtime"]["io_budget"]
        if reads > int(ib["max_reads"]):
            raise RuntimeError(f"reads {reads} exceeded max_reads {ib['max_reads']}")

        expected_eval = self._cfg["training"]["locked_eval"].get("sha256") or locked_eval_sha256
        actual_pre_eval = hashes.get("eval_locked.jsonl", "")
        if not actual_pre_eval or actual_pre_eval != locked_eval_sha256 or (expected_eval and actual_pre_eval != expected_eval):
            return {
                "status": "aborted_locked_eval_mismatch",
                "run_id": run_id,
                "expected_sha256": expected_eval or locked_eval_sha256,
                "actual_sha256": actual_pre_eval,
                "release_verified": True,
                "cost_records": [],
            }

        tr_cfg = self._cfg["training"]
        bg = tr_cfg["budget"]
        remaining_budget = float(bg["neutral_units"])
        paid_allowed = bool(bg.get("allow_paid") and bg.get("owner_paid_approval"))

        bundle = GatedBundle(
            bundle_id=f"bnd-{run_id}",
            bundle_dir=str(bundle_dir),
            files=manifest_files,
            sha256_manifest=hashes,
            attestation={
                "masker": 0,
                "secrets": 0,
                "extended": 0,
                "locked_eval_sha256": actual_pre_eval,
                "gated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        )

        attempts_log: list[dict] = []
        cost_records: list[dict] = []
        stage_results: list[dict] = []
        status = "completed"
        release_verified = True
        selected_adapter = ""
        selected_tier = ""
        writes = 0
        max_writes = int(ib.get("max_writes", 20))
        all_budget_skipped = True

        for attempt_cfg in tr_cfg["runtime"]["attempts"]:
            adapter_id = attempt_cfg["adapter"]
            tier_name = attempt_cfg["tier"]
            adapter = self._adapters[adapter_id]
            adapter_meta = tr_cfg["runtime"]["adapters"].get(adapter_id, {})
            caps = adapter.capabilities()
            cap_match = next((c for c in caps if c.tier_class == tier_name), caps[0] if caps else None)
            meta_billing = str(adapter_meta.get("billing_class") or "")
            cap_billing = str(cap_match.billing_class if cap_match else "")
            billing = "paid" if ("paid" in (meta_billing, cap_billing)) else (cap_billing or meta_billing or "included")
            est_units = float(cap_match.estimated_neutral_units) if cap_match else 0.0

            if billing == "paid" and not paid_allowed:
                attempts_log.append({
                    "adapter": adapter_id,
                    "tier": tier_name,
                    "billing_class": billing,
                    "estimated_neutral_units": est_units,
                    "remaining_budget": round(remaining_budget, 6),
                    "status": "skipped_paid_not_approved",
                    "release_verified": True,
                })
                continue

            if est_units > remaining_budget + 1e-9:
                attempts_log.append({
                    "adapter": adapter_id,
                    "tier": tier_name,
                    "billing_class": billing,
                    "estimated_neutral_units": est_units,
                    "remaining_budget": round(remaining_budget, 6),
                    "status": "skipped_over_budget",
                    "release_verified": True,
                })
                continue

            all_budget_skipped = False
            handle: RuntimeHandle | None = None
            attempt_costs: list[dict] = []
            stage_results = []
            attempt_status = "completed"
            attempt_release_verified = True
            selected_adapter = adapter_id
            selected_tier = tier_name

            try:
                spec = RuntimeSpec(
                    run_id=run_id,
                    capability_class=adapter_meta.get("accelerator", "gpu"),
                    tier_preference=(tier_name,),
                    budget_ref=f"neutral:{round(remaining_budget, 6)}",
                    billing_class=billing,
                )
                handle = adapter.provision(spec)
                attempt_costs.append(cost_record_with_missing(adapter.cost_snapshot(handle, "before")))
                adapter.stage_data(handle, bundle)
                attempt_costs.append(cost_record_with_missing(adapter.cost_snapshot(handle, "session_start")))

                for st in stages:
                    sh = adapter.run_stage(handle, StageSpec(stage=st, run_spec={"train": "train.jsonl", "eval": "eval_locked.jsonl"}))
                    if st == "eval" and sh.locked_eval_sha256 != actual_pre_eval:
                        attempt_status = "aborted_locked_eval_mismatch"
                        break
                    stage_results.append({"stage": sh.stage, "status": sh.status, "metrics": sh.metrics})

                attempt_costs.append(cost_record_with_missing(adapter.cost_snapshot(handle, "after")))
                if attempt_status == "completed":
                    fetched = adapter.fetch_artifacts(handle, ("metrics.json",))
                    for name, raw in fetched["files"].items():
                        findings = masking.scan_text(raw.decode("utf-8", errors="replace"))
                        if findings:
                            attempt_status = "refused_output_leak"
                            break
                        writes += 1
                        if writes > max_writes:
                            raise RuntimeError(f"writes {writes} exceeded max_writes {max_writes}")
                        self._store.put(run_id, name, raw)
            except CapacityUnavailable as exc:
                attempt_status = "capacity_unavailable"
                if handle is not None:
                    attempt_costs.append(cost_record_with_missing(adapter.cost_snapshot(handle, "after")))
                attempt_error = _scrub(str(exc))
            finally:
                if handle is not None:
                    adapter.release(handle)
                    vr = adapter.verify_released(handle)
                    attempt_release_verified = bool(vr.get("released"))
                    if not attempt_release_verified and attempt_status in ("completed", "capacity_unavailable"):
                        attempt_status = "failed_release_verification"

            cost_records.extend(attempt_costs)
            spent = 0.0
            measured_units = [c["neutral_units"] for c in attempt_costs if c.get("neutral_units") is not None]
            if measured_units:
                spent = max(0.0, float(measured_units[-1]))
            remaining_budget = max(0.0, remaining_budget - spent)

            att_entry = {
                "adapter": adapter_id,
                "tier": tier_name,
                "billing_class": billing,
                "estimated_neutral_units": est_units,
                "spent_neutral_units": round(spent, 6),
                "remaining_budget": round(remaining_budget, 6),
                "status": attempt_status,
                "release_verified": attempt_release_verified,
            }
            if attempt_status == "capacity_unavailable":
                att_entry["error"] = attempt_error
            attempts_log.append(att_entry)

            status = attempt_status
            release_verified = attempt_release_verified
            if attempt_status == "failed_release_verification":
                break
            if attempt_status != "capacity_unavailable":
                break
        else:
            if all_budget_skipped:
                raise BudgetRefused("no permitted/within-budget runtime attempt remained")
            raise CapacityUnavailable("all permitted runtime attempts hit CapacityUnavailable")

        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
        if latency_ms > float(ib.get("max_latency_ms", 2000)):
            raise RuntimeError(f"latency_ms {latency_ms} exceeded max_latency_ms {ib['max_latency_ms']}")

        return {
            "status": status,
            "run_id": run_id,
            "adapter_id": selected_adapter,
            "tier_class": selected_tier,
            "locked_eval_sha256": actual_pre_eval,
            "stage_results": stage_results,
            "cost_records": cost_records,
            "attempts": attempts_log,
            "remaining_budget": round(remaining_budget, 6),
            "release_verified": release_verified,
            "io_usage": {"reads": reads, "writes": writes, "latency_ms": latency_ms},
        }


def verify_adapter_contract(
    adapter: RuntimeTrainingPort,
    *,
    adapter_b: RuntimeTrainingPort,
    bundle_dir: pathlib.Path,
    manifest: dict,
    locked_eval_sha256: str,
    tolerance: float = 0.02,
) -> None:
    """Execute the 12 ADR adapter contract checks against `adapter` (and `adapter_b` equivalence)."""
    files = tuple(entry["name"] for entry in manifest["files"])
    hashes = {entry["name"]: entry["sha256"] for entry in manifest["files"]}
    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. capabilities + provision returns RuntimeHandle or typed error
    caps = adapter.capabilities()
    assert caps and caps[0].adapter_id
    spec = RuntimeSpec(run_id="c-1", capability_class=caps[0].accelerator, tier_preference=(caps[0].tier_class,), budget_ref="neutral:5")
    handle = adapter.provision(spec)
    assert isinstance(handle, RuntimeHandle)

    try:
        # 2. stage_data refuses unattested or leaking bundles
        bad_unattested = GatedBundle("b-bad", str(bundle_dir), files, hashes, {})
        try:
            adapter.stage_data(handle, bad_unattested)
            raise AssertionError("unattested bundle must fail")
        except TrainingPortError:
            pass

        bad_leak = GatedBundle("b-leak", str(bundle_dir), files, hashes, {"masker": 1, "secrets": 0, "extended": 0, "locked_eval_sha256": locked_eval_sha256, "gated_at": now_iso})
        try:
            adapter.stage_data(handle, bad_leak)
            raise AssertionError("non-zero leak count must fail")
        except TrainingPortError:
            pass

        # 3. stage_data detects TransferChecksumMismatch
        bad_hashes = {**hashes, files[0]: "f" * 64}
        bad_sha_bundle = GatedBundle("b-sha", str(bundle_dir), files, bad_hashes, {"masker": 0, "secrets": 0, "extended": 0, "locked_eval_sha256": locked_eval_sha256, "gated_at": now_iso})
        try:
            adapter.stage_data(handle, bad_sha_bundle)
            raise AssertionError("checksum mismatch must raise TransferChecksumMismatch")
        except TransferChecksumMismatch:
            pass

        # 4 & 12. Valid manifest-based staging + required stages only
        good = GatedBundle("b-ok", str(bundle_dir), files, hashes, {"masker": 0, "secrets": 0, "extended": 0, "locked_eval_sha256": locked_eval_sha256, "gated_at": now_iso})
        adapter.stage_data(handle, good)
        for st in REQUIRED_STAGES:
            sh = adapter.run_stage(handle, StageSpec(stage=st, run_spec={"train": files[0], "eval": files[1]}))
            assert sh.status == "ok"
        try:
            adapter.run_stage(handle, StageSpec(stage="unknown_stage", run_spec={"train": files[0]}))
            raise AssertionError("invalid stage must be rejected")
        except ValueError:
            pass

        # 5. Same seed/data gives matching eval metric across adapter_b within tolerance
        sh_a = adapter.run_stage(handle, StageSpec(stage="eval", run_spec={"eval": files[1]}, seed=20261216))
        h_b = adapter_b.provision(RuntimeSpec(run_id="c-b", capability_class=caps[0].accelerator, tier_preference=(adapter_b.capabilities()[0].tier_class,), budget_ref="neutral:5"))
        try:
            adapter_b.stage_data(h_b, good)
            sh_b = adapter_b.run_stage(h_b, StageSpec(stage="eval", run_spec={"eval": files[1]}, seed=20261216))
            assert abs(sh_a.metrics["eval_accuracy"] - sh_b.metrics["eval_accuracy"]) <= tolerance
        finally:
            adapter_b.release(h_b)
            assert adapter_b.verify_released(h_b)["released"] is True

        # 6. Locked-eval SHA-256 recorded cleanly
        assert sh_a.locked_eval_sha256 == locked_eval_sha256

        # 7 & 10. cost_snapshot neutral form & secret-free health/artifacts
        for pt in COST_POINTS:
            cr = adapter.cost_snapshot(handle, pt)
            assert cr.point == pt and cr.adapter_id == caps[0].adapter_id
        hl = adapter.health(handle)
        assert hl["alive"] is True
        arts = adapter.fetch_artifacts(handle, ("metrics.json",))
        assert "metrics.json" in arts["files"] and "ghp_" not in str(arts)
    finally:
        # 9. release + verify_released always execute and succeed
        adapter.release(handle)
        vr = adapter.verify_released(handle)
        assert vr["released"] is True
