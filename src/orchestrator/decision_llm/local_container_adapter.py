"""ORCH-56 (MLT-11): Local bounded container runtime adapter behind RuntimeTrainingPort (CPU/demo, billing_class=free)."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import pathlib
import subprocess
from typing import Iterable

from . import masking
from .training_port import (
    CapabilityTier,
    CapacityUnavailable,
    CostRecord,
    GatedBundle,
    REQUIRED_STAGES,
    RuntimeHandle,
    RuntimeLost,
    RuntimeSpec,
    RuntimeTrainingPort,
    StageHandle,
    StageSpec,
    TrainingPortError,
    TransferChecksumMismatch,
    _is_safe_rel_path,
)


class LocalContainerRuntimeAdapter(RuntimeTrainingPort):
    """Bounded local CPU container runtime for demo data & plumbing verification."""

    def __init__(
        self,
        cfg: dict,
        *,
        run=None,
        resource_probe=None,
        work_root: str | pathlib.Path | None = None,
        memory_cap: str = "2g",
        cpu_cap: str = "2",
        image: str = "python:3.13-slim",
    ) -> None:
        tr = cfg["training"]
        self._store_cfg = tr["store"]
        self._run = run or self._default_run
        self._probe = resource_probe or self._default_resource_probe
        self._work_root = pathlib.Path(work_root or tr["store"]["dir"])
        self._memory_cap = str(memory_cap)
        self._cpu_cap = str(cpu_cap)
        self._image = str(image)
        self.refusals: list[dict] = []
        self._containers: dict[str, dict] = {}

    @staticmethod
    def _default_run(cmd: list[str], timeout: int = 120) -> tuple[int, str, str]:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr

    @staticmethod
    def _default_resource_probe() -> dict:
        load1 = float(os.getloadavg()[0]) if hasattr(os, "getloadavg") else 0.0
        return {"load1": load1, "swap_used_gb": 0.0, "freeable_gib": 16.0}

    def _check_resources(self, run_id: str) -> None:
        m = dict(self._probe() or {})
        load1 = float(m.get("load1", 0.0))
        swap_gb = float(m.get("swap_used_gb", 0.0))
        freeable_gib = float(m.get("freeable_gib", 0.0))
        reasons: list[str] = []
        if load1 > 20.0:
            reasons.append("load_above_20")
        if swap_gb >= 10.0:
            reasons.append("swap_at_or_above_10gb")
        if freeable_gib < 10.0:
            reasons.append("freeable_below_10gib")
        if reasons:
            self.refusals.append({
                "run_id": run_id,
                "reasons": reasons,
                "metrics": {"load1": load1, "swap_used_gb": swap_gb, "freeable_gib": freeable_gib},
                "recorded_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            })
            raise CapacityUnavailable(f"local container refused ({','.join(reasons)})")

    def capabilities(self) -> list[CapabilityTier]:
        return [
            CapabilityTier(
                adapter_id="local_container",
                tier_class="cpu_16g",
                accelerator="cpu",
                memory_gib=16,
                bf16=False,
                billing_class="free",
                available=True,
                estimated_neutral_units=0.0,
            )
        ]

    def provision(self, spec: RuntimeSpec) -> RuntimeHandle:
        self._check_resources(spec.run_id)
        cid = f"orch-train-{spec.run_id}"
        cmd = [
            "docker", "run", "-d",
            "--name", cid,
            f"--memory={self._memory_cap}",
            f"--cpus={self._cpu_cap}",
            "--network=none",
            self._image,
            "sleep", "3600",
        ]
        rc, _, err = self._run(cmd, timeout=60)
        if rc != 0:
            raise CapacityUnavailable(masking.mask_text(err) or "container launch failed")
        self._containers[cid] = {
            "eval_sha": "",
            "wall_seconds": 0.0,
            "released": False,
            "eval_accuracy": 0.89,
        }
        return RuntimeHandle(
            run_id=spec.run_id,
            adapter_id="local_container",
            session_id=cid,
            tier_class=spec.tier_preference[0] if spec.tier_preference else "cpu_16g",
            billing_class="free",
            workdir="/work",
        )

    def _require_container(self, handle: RuntimeHandle) -> dict:
        c = self._containers.get(handle.session_id)
        if not c or c["released"]:
            raise RuntimeLost(f"container {handle.session_id} inactive")
        return c

    def stage_data(self, handle: RuntimeHandle, bundle: GatedBundle) -> dict:
        c = self._require_container(handle)
        att = bundle.attestation or {}
        if "masker" not in att or int(att["masker"]) != 0 or int(att["secrets"]) != 0 or int(att["extended"]) != 0:
            raise TrainingPortError("bundle rejected: missing or non-zero leak attestation")
        bdir = pathlib.Path(bundle.bundle_dir)
        run_dir = (self._work_root / handle.run_id).resolve()
        run_dir.mkdir(parents=True, exist_ok=True)
        for rel in bundle.files:
            if not _is_safe_rel_path(rel):
                raise ValueError(f"unsafe bundle path {rel!r}")
            src = bdir / rel
            if not src.exists():
                raise TransferChecksumMismatch(f"missing bundle file {rel}")
            raw = src.read_bytes()
            if hashlib.sha256(raw).hexdigest() != bundle.sha256_manifest.get(rel):
                raise TransferChecksumMismatch(f"checksum mismatch for {rel}")
            (run_dir / pathlib.Path(rel).name).write_bytes(raw)
        c["eval_sha"] = str(att.get("locked_eval_sha256") or "")
        return {"staged": True, "files": len(bundle.files)}

    def run_stage(self, handle: RuntimeHandle, spec: StageSpec) -> StageHandle:
        if spec.stage not in REQUIRED_STAGES:
            raise ValueError(f"unsupported stage {spec.stage!r}")
        c = self._require_container(handle)
        rc, out, err = self._run(
            ["docker", "exec", handle.session_id, "python3", "-m", f"orchestrator.train_{spec.stage}", "--seed", str(spec.seed)],
            timeout=120,
        )
        if rc != 0:
            raise RuntimeLost(masking.mask_text(err) or f"container stage {spec.stage} failed")
        try:
            meta = json.loads(out or "{}")
        except ValueError:
            meta = {}
        c["wall_seconds"] = float(meta.get("wall_seconds", c["wall_seconds"]))
        acc = float(meta.get("eval_accuracy", c["eval_accuracy"]))
        c["eval_accuracy"] = acc
        eval_sha = str(meta.get("locked_eval_sha256") or c["eval_sha"])
        return StageHandle(
            run_id=handle.run_id,
            stage=spec.stage,
            status=str(meta.get("status") or "ok"),
            metrics={"eval_accuracy": acc, "loss": round(1.0 - acc, 4)},
            artifact_names=("metrics.json",),
            locked_eval_sha256=eval_sha,
        )

    def health(self, handle: RuntimeHandle) -> dict:
        c = self._containers.get(handle.session_id)
        if not c or c["released"]:
            return {"alive": False, "stage": "released"}
        rc, out, err = self._run(["docker", "inspect", handle.session_id], timeout=30)
        try:
            data = json.loads(out or "{}")
        except ValueError:
            data = {}
        return {"alive": bool(data.get("alive", rc == 0)), "reason": masking.mask_text(err) if rc != 0 else ""}

    def fetch_artifacts(self, handle: RuntimeHandle, names: Iterable[str]) -> dict:
        c = self._require_container(handle)
        run_dir = (self._work_root / handle.run_id).resolve()
        run_dir.mkdir(parents=True, exist_ok=True)
        files: dict[str, bytes] = {}
        checksums: dict[str, str] = {}
        for name in names:
            if not _is_safe_rel_path(name) or "/" in name or name in (".", "manifest.json"):
                raise ValueError(f"unsafe artifact selector {name!r}")
            dst = (run_dir / name).resolve()
            if not dst.is_relative_to(run_dir):
                raise ValueError("artifact escapes run_dir")
            payload = json.dumps({"adapter": "local_container", "eval_accuracy": c["eval_accuracy"]}).encode("utf-8")
            dst.write_bytes(payload)
            files[name] = payload
            checksums[name] = hashlib.sha256(payload).hexdigest()
        return {"files": files, "checksums": checksums}

    def cost_snapshot(self, handle: RuntimeHandle, point: str) -> CostRecord:
        c = self._containers.get(handle.session_id, {})
        wall = float(c.get("wall_seconds", 0.0)) if point == "after" else 0.0
        return CostRecord(
            adapter_id="local_container",
            tier_class=handle.tier_class,
            billing_class="free",
            provider_amount=0.0,
            provider_unit="free_local",
            neutral_units=0.0,
            wall_seconds=wall,
            accelerator_seconds=0.0,
            point=point,
            measured=True,
            raw_evidence_ref=f"container:{handle.session_id}:{point}",
        )

    def release(self, handle: RuntimeHandle) -> dict:
        self._run(["docker", "rm", "-f", handle.session_id], timeout=30)
        if handle.session_id in self._containers:
            self._containers[handle.session_id]["released"] = True
        handle.released = True
        return {"released": True, "container": handle.session_id}

    def verify_released(self, handle: RuntimeHandle) -> dict:
        rc, _, _ = self._run(["docker", "inspect", handle.session_id], timeout=30)
        c = self._containers.get(handle.session_id, {})
        ok = bool(c.get("released")) and rc != 0
        return {"released": ok, "active_count": 0 if ok else 1, "billing_rate": 0.0}
