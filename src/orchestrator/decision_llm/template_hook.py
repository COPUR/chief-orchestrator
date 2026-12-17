"""ORCH-57 (MLT-13): Template lora_gpu and demo_cpu hooks routed through RuntimeTrainingPort & TrainingController."""
from __future__ import annotations

import pathlib

from .training_port import (
    ArtifactStorePort,
    CapabilityTier,
    LocalArtifactStoreAdapter,
    RuntimeTrainingPort,
    TrainingController,
)


def select_precision_from_capability(cap: CapabilityTier) -> str:
    """Choose training numeric precision strictly from neutral accelerator capability flags."""
    if cap.bf16:
        return "bf16"
    if str(cap.accelerator).lower() == "gpu":
        return "fp16"
    return "fp32"


class TemplateStageHook:
    """Replaces placeholder template hooks (lora_gpu, demo_cpu) via the provider-agnostic port."""

    def __init__(
        self,
        cfg: dict,
        *,
        adapters: dict[str, RuntimeTrainingPort],
        artifact_store: ArtifactStorePort | None = None,
    ) -> None:
        self._cfg = cfg
        store_dir = pathlib.Path(cfg["training"]["store"]["dir"])
        self._store = artifact_store or LocalArtifactStoreAdapter(store_dir)
        self._adapters = dict(adapters)
        self._controller = TrainingController(cfg, adapters=self._adapters, artifact_store=self._store)

    def _precision_for(self, adapter_id: str, tier_name: str, *, default_acc: str) -> str:
        adapter = self._adapters.get(adapter_id)
        if adapter is not None:
            caps = adapter.capabilities()
            cap = next((c for c in caps if c.tier_class == tier_name), caps[0] if caps else None)
            if cap is not None:
                return select_precision_from_capability(cap)
        return "fp16" if default_acc == "gpu" else "fp32"

    def lora_gpu(
        self,
        *,
        actor: dict | None,
        run_id: str,
        bundle_dir: pathlib.Path,
        leak_counts: tuple[int, int, int],
        locked_eval_sha256: str,
    ) -> dict:
        res = self._controller.run(
            actor=actor,
            run_id=run_id,
            bundle_dir=pathlib.Path(bundle_dir),
            leak_counts=leak_counts,
            locked_eval_sha256=locked_eval_sha256,
            stages=("sft", "dpo", "eval"),
        )
        res["precision"] = self._precision_for(res.get("adapter_id", ""), res.get("tier_class", ""), default_acc="gpu")
        res["mode"] = "lora_gpu"
        return res

    def demo_cpu(
        self,
        *,
        actor: dict | None,
        run_id: str,
        bundle_dir: pathlib.Path,
        leak_counts: tuple[int, int, int],
        locked_eval_sha256: str,
    ) -> dict:
        res = self._controller.run(
            actor=actor,
            run_id=run_id,
            bundle_dir=pathlib.Path(bundle_dir),
            leak_counts=leak_counts,
            locked_eval_sha256=locked_eval_sha256,
            stages=("sft", "eval"),
        )
        res["precision"] = self._precision_for(res.get("adapter_id", ""), res.get("tier_class", ""), default_acc="cpu")
        res["mode"] = "demo_cpu"
        return res
