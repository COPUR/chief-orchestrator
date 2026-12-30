"""ORCH-56 (MLT-11): LocalContainerRuntimeAdapter (CPU/demo, bounded container, free billing, Mac safety guard)."""
from __future__ import annotations

import hashlib
import json
import pathlib
import sys

import pytest

SRC = pathlib.Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from orchestrator import config as cfg_mod  # noqa: E402
from orchestrator.decision_llm.local_container_adapter import LocalContainerRuntimeAdapter  # noqa: E402
from orchestrator.decision_llm.training_port import (  # noqa: E402
    CapabilityTier,
    CapacityUnavailable,
    FakeNeutralRuntimeAdapter,
    LocalArtifactStoreAdapter,
    RuntimeSpec,
    TrainingController,
    verify_adapter_contract,
)


def _bundle(tmp_path: pathlib.Path) -> tuple[pathlib.Path, dict, str]:
    d = tmp_path / "bundle"
    d.mkdir(parents=True, exist_ok=True)
    train_b = b'{"prompt":"p1","completion":"c1"}\n'
    eval_b = b'{"prompt":"eq","expected":"ea"}\n'
    (d / "train.jsonl").write_bytes(train_b)
    (d / "eval_locked.jsonl").write_bytes(eval_b)
    eval_sha = hashlib.sha256(eval_b).hexdigest()
    manifest = {
        "files": [
            {"name": "train.jsonl", "sha256": hashlib.sha256(train_b).hexdigest()},
            {"name": "eval_locked.jsonl", "sha256": eval_sha},
        ]
    }
    return d, manifest, eval_sha


class _FakeDockerRunner:
    def __init__(self, *, eval_sha: str = "") -> None:
        self.eval_sha = eval_sha
        self.commands: list[list[str]] = []
        self.running: set[str] = set()

    def __call__(self, cmd: list[str], timeout: int = 120) -> tuple[int, str, str]:
        self.commands.append(list(cmd))
        sub = cmd[1] if len(cmd) > 1 else ""
        if sub == "run":
            cid = cmd[cmd.index("--name") + 1]
            self.running.add(cid)
            return 0, cid + "\n", ""
        if sub == "exec":
            return 0, json.dumps({"status": "ok", "eval_accuracy": 0.89, "locked_eval_sha256": self.eval_sha, "wall_seconds": 12.0}), ""
        if sub == "inspect":
            cid = cmd[-1]
            return (0 if cid in self.running else 1), json.dumps({"alive": cid in self.running}), ""
        if sub == "rm":
            cid = cmd[-1]
            self.running.discard(cid)
            return 0, "", ""
        return 1, "", f"unexpected cmd {cmd}"


def test_local_container_adapter_passes_all_12_adr_contract_tests(tmp_path):
    d, manifest, eval_sha = _bundle(tmp_path)
    cfg = cfg_mod.load(None, env={})
    runner = _FakeDockerRunner(eval_sha=eval_sha)
    safe_probe = lambda: {"load1": 4.2, "swap_used_gb": 0.5, "freeable_gib": 16.0}
    adapter = LocalContainerRuntimeAdapter(cfg, run=runner, resource_probe=safe_probe, work_root=tmp_path / "lc-work")
    adapter_b = FakeNeutralRuntimeAdapter(adapter_id="fake_cpu", accelerator="cpu", eval_score=0.89)

    verify_adapter_contract(
        adapter,
        adapter_b=adapter_b,
        bundle_dir=d,
        manifest=manifest,
        locked_eval_sha256=eval_sha,
        tolerance=0.02,
    )
    run_cmds = [c for c in runner.commands if len(c) > 1 and c[1] == "run"]
    assert run_cmds and any(arg.startswith("--memory=") for arg in run_cmds[0])
    assert any(arg.startswith("--cpus=") for arg in run_cmds[0])
    caps = adapter.capabilities()
    assert caps[0].billing_class == "free" and caps[0].estimated_neutral_units == 0.0
    assert runner.running == set()


@pytest.mark.parametrize(
    ("metrics", "expected_reason"),
    [
        ({"load1": 21.5, "swap_used_gb": 0.0, "freeable_gib": 18.0}, "load_above_20"),
        ({"load1": 5.0, "swap_used_gb": 10.2, "freeable_gib": 18.0}, "swap_at_or_above_10gb"),
        ({"load1": 5.0, "swap_used_gb": 0.0, "freeable_gib": 8.5}, "freeable_below_10gib"),
    ],
)
def test_local_container_refuses_and_records_when_host_resources_unsafe(tmp_path, metrics, expected_reason):
    cfg = cfg_mod.load(None, env={})
    runner = _FakeDockerRunner()
    adapter = LocalContainerRuntimeAdapter(cfg, run=runner, resource_probe=lambda: metrics, work_root=tmp_path / "lc-ref")
    with pytest.raises(CapacityUnavailable):
        adapter.provision(RuntimeSpec(run_id="r-unsafe", capability_class="cpu", tier_preference=("cpu_16g",), budget_ref="neutral:0", billing_class="free"))
    assert runner.commands == []
    assert len(adapter.refusals) == 1
    assert expected_reason in adapter.refusals[0]["reasons"]


def test_local_container_runs_with_controller_and_free_zero_cost(tmp_path):
    d, _, eval_sha = _bundle(tmp_path)
    cfg = cfg_mod.load(None, env={})
    cfg["training"]["locked_eval"]["sha256"] = eval_sha
    cfg["training"]["store"]["dir"] = str(tmp_path / "store")
    cfg["training"]["runtime"]["attempts"] = [{"adapter": "local_container", "tier": "cpu_16g"}]

    runner = _FakeDockerRunner(eval_sha=eval_sha)
    adapter = LocalContainerRuntimeAdapter(
        cfg,
        run=runner,
        resource_probe=lambda: {"load1": 3.0, "swap_used_gb": 0.0, "freeable_gib": 18.0},
        work_root=tmp_path / "lc-ctrl",
    )
    res = TrainingController(cfg, adapters={"local_container": adapter}, artifact_store=LocalArtifactStoreAdapter(tmp_path / "st")).run(
        actor={"user": "plt", "role": "trainer"},
        run_id="r-lc-1",
        bundle_dir=d,
        leak_counts=(0, 0, 0),
        locked_eval_sha256=eval_sha,
    )
    assert res["status"] == "completed"
    assert res["adapter_id"] == "local_container"
    assert res["release_verified"] is True
    assert res["cost_records"][-1]["billing_class"] == "free"
    assert res["cost_records"][-1]["neutral_units"] == 0.0


def test_local_container_adapter_error_paths_and_default_probe(tmp_path):
    from orchestrator.decision_llm.training_port import GatedBundle, REQUIRED_STAGES, RuntimeLost, StageSpec, TransferChecksumMismatch

    cfg = cfg_mod.load(None, env={})
    probe = LocalContainerRuntimeAdapter._default_resource_probe()
    assert "load1" in probe and probe["freeable_gib"] >= 10.0

    # Launch failure masks error text and raises CapacityUnavailable
    bad_launch = LocalContainerRuntimeAdapter(
        cfg,
        run=lambda cmd, timeout=120: (1, "", "docker daemon refused"),
        resource_probe=lambda: {"load1": 1.0, "swap_used_gb": 0.0, "freeable_gib": 16.0},
        work_root=tmp_path / "lc-err",
    )
    with pytest.raises(CapacityUnavailable):
        bad_launch.provision(RuntimeSpec(run_id="r-fail", capability_class="cpu", tier_preference=("cpu_16g",), budget_ref="neutral:0", billing_class="free"))

    # Active container edge cases: missing bundle file, stage exec failure, non-JSON health, and released health
    def _flaky_runner(cmd: list[str], timeout: int = 120) -> tuple[int, str, str]:
        sub = cmd[1] if len(cmd) > 1 else ""
        if sub == "run":
            return 0, "cid\n", ""
        if sub == "exec":
            return 1, "", "stage exploded"
        if sub == "inspect":
            return 0, "not-json", ""
        if sub == "rm":
            return 0, "", ""
        return 1, "", ""

    ad = LocalContainerRuntimeAdapter(
        cfg,
        run=_flaky_runner,
        resource_probe=lambda: {"load1": 1.0, "swap_used_gb": 0.0, "freeable_gib": 16.0},
        work_root=tmp_path / "lc-err2",
    )
    h = ad.provision(RuntimeSpec(run_id="r-err2", capability_class="cpu", tier_preference=("cpu_16g",), budget_ref="neutral:0", billing_class="free"))
    assert ad.health(h)["alive"] is True
    missing_bundle = GatedBundle(
        bundle_id="b-missing",
        bundle_dir=str(tmp_path),
        files=("does-not-exist.jsonl",),
        sha256_manifest={"does-not-exist.jsonl": "0" * 64},
        attestation={"masker": 0, "secrets": 0, "extended": 0},
    )
    with pytest.raises(TransferChecksumMismatch):
        ad.stage_data(h, missing_bundle)
    with pytest.raises(RuntimeLost):
        ad.run_stage(h, StageSpec(stage=REQUIRED_STAGES[0], run_spec={}, seed=1))
    ad.release(h)
    assert ad.health(h) == {"alive": False, "stage": "released"}


def test_local_container_adapter_feature_parses_scenarios():
    feature = (
        pathlib.Path(__file__).resolve().parents[2]
        / "tests"
        / "acceptance"
        / "features"
        / "plt"
        / "37_local_container_runtime_adapter.feature"
    )
    text = feature.read_text(encoding="utf-8")
    assert "@PLT-778" in text and "@ORCH-56" in text
    scenarios = [line.strip() for line in text.splitlines() if line.strip().startswith("Scenario:")]
    assert len(scenarios) == 3
