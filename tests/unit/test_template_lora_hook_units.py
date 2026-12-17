"""ORCH-57 (MLT-13): Template lora_gpu & demo_cpu hooks on RuntimeTrainingPort with capability-based precision."""
from __future__ import annotations

import hashlib
import inspect
import pathlib
import sys

import pytest

SRC = pathlib.Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from orchestrator import config as cfg_mod  # noqa: E402
from orchestrator.decision_llm.template_hook import (  # noqa: E402
    TemplateStageHook,
    select_precision_from_capability,
)
from orchestrator.decision_llm.training_port import (  # noqa: E402
    CapabilityTier,
    FakeNeutralRuntimeAdapter,
    LocalArtifactStoreAdapter,
)


def _bundle(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str]:
    d = tmp_path / "bundle"
    d.mkdir(parents=True, exist_ok=True)
    (d / "train.jsonl").write_text('{"prompt":"p","completion":"c"}\n', encoding="utf-8")
    eval_b = b'{"prompt":"eq","expected":"ea"}\n'
    (d / "eval_locked.jsonl").write_bytes(eval_b)
    return d, hashlib.sha256(eval_b).hexdigest()


def test_precision_selected_strictly_from_neutral_capabilities_not_tier_names():
    cap_bf16 = CapabilityTier("fake", "opaque_tier_alpha", "gpu", 40, bf16=True, billing_class="included")
    cap_gpu_nobf16 = CapabilityTier("fake", "opaque_tier_a100_alias", "gpu", 16, bf16=False, billing_class="included")
    cap_cpu = CapabilityTier("fake", "cpu_tier", "cpu", 16, bf16=False, billing_class="free")

    assert select_precision_from_capability(cap_bf16) == "bf16"
    assert select_precision_from_capability(cap_gpu_nobf16) == "fp16"
    assert select_precision_from_capability(cap_cpu) == "fp32"

    src = inspect.getsource(select_precision_from_capability)
    for tier_tok in ("A100", "L4", "T4", "H100"):
        assert tier_tok not in src


def test_lora_gpu_runs_sft_dpo_eval_through_port_and_writes_store(tmp_path):
    d, eval_sha = _bundle(tmp_path)
    cfg = cfg_mod.load(None, env={})
    cfg["training"]["locked_eval"]["sha256"] = eval_sha
    cfg["training"]["store"]["dir"] = str(tmp_path / "store")
    cfg["training"]["runtime"]["attempts"] = [{"adapter": "rented_notebook_gpu", "tier": "gpu_24g"}]

    gpu_adapter = FakeNeutralRuntimeAdapter(adapter_id="rented_notebook_gpu", accelerator="gpu", eval_score=0.92)
    store = LocalArtifactStoreAdapter(pathlib.Path(cfg["training"]["store"]["dir"]))
    hook = TemplateStageHook(cfg, adapters={"rented_notebook_gpu": gpu_adapter}, artifact_store=store)

    res = hook.lora_gpu(
        actor={"user": "plt", "role": "trainer"},
        run_id="tpl-gpu-1",
        bundle_dir=d,
        leak_counts=(0, 0, 0),
        locked_eval_sha256=eval_sha,
    )
    assert res["status"] == "completed"
    assert res["precision"] == "bf16"
    assert [s["stage"] for s in res["stage_results"]] == ["sft", "dpo", "eval"]
    assert res["release_verified"] is True
    assert "metrics.json" in store.list("tpl-gpu-1")


def test_demo_cpu_hook_continues_working_through_same_port(tmp_path):
    d, eval_sha = _bundle(tmp_path)
    cfg = cfg_mod.load(None, env={})
    cfg["training"]["locked_eval"]["sha256"] = eval_sha
    cfg["training"]["store"]["dir"] = str(tmp_path / "store-cpu")
    cfg["training"]["runtime"]["attempts"] = [{"adapter": "local_container", "tier": "cpu_16g"}]

    cpu_adapter = FakeNeutralRuntimeAdapter(adapter_id="local_container", accelerator="cpu")
    store = LocalArtifactStoreAdapter(pathlib.Path(cfg["training"]["store"]["dir"]))
    hook = TemplateStageHook(cfg, adapters={"local_container": cpu_adapter}, artifact_store=store)

    res = hook.demo_cpu(
        actor={"user": "plt", "role": "trainer"},
        run_id="tpl-cpu-1",
        bundle_dir=d,
        leak_counts=(0, 0, 0),
        locked_eval_sha256=eval_sha,
    )
    assert res["status"] == "completed"
    assert res["precision"] == "fp32"
    assert [s["stage"] for s in res["stage_results"]] == ["sft", "eval"]
    assert res["release_verified"] is True
