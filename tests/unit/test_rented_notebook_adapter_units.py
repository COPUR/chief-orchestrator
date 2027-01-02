"""ORCH-55 (MLT-10): RentedNotebookGpuAdapter behind RuntimeTrainingPort with 12-item ADR contract verification."""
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
from orchestrator.decision_llm.rented_notebook_adapter import RentedNotebookGpuAdapter  # noqa: E402
from orchestrator.decision_llm.training_port import (  # noqa: E402
    AuthFailed,
    CapacityUnavailable,
    FakeNeutralRuntimeAdapter,
    GatedBundle,
    LocalArtifactStoreAdapter,
    RuntimeSpec,
    StageSpec,
    TrainingController,
    cost_record_with_missing,
    verify_adapter_contract,
)


def _bundle(tmp_path: pathlib.Path) -> tuple[pathlib.Path, dict, str]:
    d = tmp_path / "bundle"
    d.mkdir(parents=True, exist_ok=True)
    train_b = b'{"prompt":"p1","completion":"c1"}\n{"prompt":"p2","completion":"c2"}\n'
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


class _FakeColabRunner:
    """Deterministic local CLI simulator for RentedNotebookGpuAdapter tests (zero live Colab calls)."""

    def __init__(self, *, mode: str = "ok", eval_sha: str = "", missing_usage: bool = False) -> None:
        self.mode = mode
        self.eval_sha = eval_sha
        self.missing_usage = missing_usage
        self.commands: list[list[str]] = []
        self.active_sessions: dict[str, dict] = {}
        self.stopped: list[str] = []

    def __call__(self, cmd: list[str], timeout: int = 120) -> tuple[int, str, str]:
        self.commands.append(list(cmd))
        sub = cmd[1] if len(cmd) > 1 else ""
        if self.mode == "auth_error" and sub in ("usage", "new"):
            return 1, "", f"OAuth2 auth expired for user@example.com with ghp_{'A' * 36}"
        if sub == "usage":
            if self.missing_usage:
                return 0, json.dumps({}), ""
            return 0, json.dumps({"balance": 92.5, "monthly_used": 7.5, "active_sessions": len(self.active_sessions)}), ""
        if sub == "new":
            if self.mode == "no_capacity":
                return 1, "", "Cannot connect to GPU backend: no capacity available"
            sess = cmd[cmd.index("-s") + 1]
            gpu = cmd[cmd.index("--gpu") + 1]
            self.active_sessions[sess] = {"gpu": gpu, "billing_rate": 2.73}
            return 0, json.dumps({"session": sess, "gpu": gpu}), ""
        if sub == "upload":
            return 0, json.dumps({"uploaded": True, "remote": cmd[-1]}), ""
        if sub == "exec":
            sess = cmd[cmd.index("-s") + 1]
            if self.mode == "lost":
                self.active_sessions.pop(sess, None)
                return 1, "", "session disconnected"
            return 0, json.dumps({"status": "ok", "eval_accuracy": 0.91, "locked_eval_sha256": self.eval_sha, "units_used": 2.73, "wall_seconds": 3600.0}), ""
        if sub == "status":
            sess = cmd[cmd.index("-s") + 1]
            alive = sess in self.active_sessions
            return (0 if alive else 1), json.dumps({"alive": alive, "stage": "running" if alive else "stopped"}), ""
        if sub == "download":
            dst = pathlib.Path(cmd[-1])
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(b'{"eval_accuracy": 0.91}')
            return 0, json.dumps({"downloaded": dst.name}), ""
        if sub == "stop":
            sess = cmd[cmd.index("-s") + 1]
            self.active_sessions.pop(sess, None)
            self.stopped.append(sess)
            return 0, json.dumps({"stopped": sess, "billing_rate": 0.0}), ""
        return 1, "", f"unknown cmd: {cmd}"


def test_rented_notebook_adapter_passes_all_12_adr_contract_tests(tmp_path):
    d, manifest, eval_sha = _bundle(tmp_path)
    cfg = cfg_mod.load(None, env={})
    runner = _FakeColabRunner(eval_sha=eval_sha)
    adapter = RentedNotebookGpuAdapter(cfg, run=runner, chunk_size=16, work_root=tmp_path / "rented-work")
    adapter_b = FakeNeutralRuntimeAdapter(adapter_id="fake_gpu", accelerator="gpu", eval_score=0.91)

    verify_adapter_contract(
        adapter,
        adapter_b=adapter_b,
        bundle_dir=d,
        manifest=manifest,
        locked_eval_sha256=eval_sha,
        tolerance=0.05,
    )
    assert any("new" in c for c in runner.commands)
    assert any("upload" in c for c in runner.commands)
    assert any("--background" in c for c in runner.commands)
    assert any("stop" in c for c in runner.commands)
    assert runner.active_sessions == {}


def test_rented_notebook_error_mapping_and_cost_snapshot_missing_handling(tmp_path):
    _, _, eval_sha = _bundle(tmp_path)
    cfg = cfg_mod.load(None, env={})

    auth_runner = _FakeColabRunner(mode="auth_error", eval_sha=eval_sha)
    auth_adapter = RentedNotebookGpuAdapter(cfg, run=auth_runner, work_root=tmp_path / "w1")
    with pytest.raises(AuthFailed) as exc_info:
        auth_adapter.provision(RuntimeSpec(run_id="r-auth", capability_class="gpu", tier_preference=("gpu_24g",), budget_ref="neutral:5"))
    assert "user@example.com" not in str(exc_info.value)
    assert "ghp_" not in str(exc_info.value)

    cap_runner = _FakeColabRunner(mode="no_capacity", eval_sha=eval_sha)
    cap_adapter = RentedNotebookGpuAdapter(cfg, run=cap_runner, work_root=tmp_path / "w2")
    with pytest.raises(CapacityUnavailable):
        cap_adapter.provision(RuntimeSpec(run_id="r-cap", capability_class="gpu", tier_preference=("gpu_24g",), budget_ref="neutral:5"))

    # Missing provider balance fields stay None & measured=False
    miss_runner = _FakeColabRunner(eval_sha=eval_sha, missing_usage=True)
    miss_adapter = RentedNotebookGpuAdapter(cfg, run=miss_runner, work_root=tmp_path / "w3")
    h = miss_adapter.provision(RuntimeSpec(run_id="r-miss", capability_class="gpu", tier_preference=("gpu_24g",), budget_ref="neutral:5"))
    try:
        cr = cost_record_with_missing(miss_adapter.cost_snapshot(h, "before"))
        assert cr["neutral_units"] is None and cr["measured"] is False
        assert "neutral_units" in cr["missing_fields"]
        with pytest.raises(ValueError):
            miss_adapter.fetch_artifacts(h, ("../escape",))
    finally:
        miss_adapter.release(h)
        assert miss_adapter.verify_released(h)["released"] is True
        assert miss_adapter.health(h)["alive"] is False

    # RuntimeLost when background session disconnects mid-stage
    from orchestrator.decision_llm.training_port import RuntimeLost, TrainingPortError

    lost_runner = _FakeColabRunner(mode="lost", eval_sha=eval_sha)
    lost_adapter = RentedNotebookGpuAdapter(cfg, run=lost_runner, work_root=tmp_path / "w3b")
    hl = lost_adapter.provision(RuntimeSpec(run_id="r-lost", capability_class="gpu", tier_preference=("gpu_24g",), budget_ref="neutral:5"))
    with pytest.raises(RuntimeLost):
        lost_adapter.run_stage(hl, StageSpec(stage="sft", run_spec={"train": "train.jsonl"}))

    # Malformed usage output maps to TrainingPortError
    bad_json_adapter = RentedNotebookGpuAdapter(cfg, run=lambda cmd, timeout=120: (0, "not-json{", ""), work_root=tmp_path / "w3c")
    with pytest.raises(TrainingPortError):
        bad_json_adapter.provision(RuntimeSpec(run_id="r-json", capability_class="gpu", tier_preference=("gpu_24g",), budget_ref="neutral:5"))


def test_rented_notebook_shadow_comparison_with_controller_and_provider_isolation(tmp_path):
    d, _, eval_sha = _bundle(tmp_path)
    cfg = cfg_mod.load(None, env={})
    cfg["training"]["locked_eval"]["sha256"] = eval_sha
    cfg["training"]["store"]["dir"] = str(tmp_path / "store")
    cfg["training"]["runtime"]["attempts"] = [{"adapter": "rented_notebook_gpu", "tier": "gpu_24g"}]

    runner = _FakeColabRunner(eval_sha=eval_sha)
    rented = RentedNotebookGpuAdapter(cfg, run=runner, work_root=tmp_path / "w4")
    fake = FakeNeutralRuntimeAdapter(adapter_id="rented_notebook_gpu", accelerator="gpu", eval_score=0.91)

    res_rented = TrainingController(cfg, adapters={"rented_notebook_gpu": rented}, artifact_store=LocalArtifactStoreAdapter(tmp_path / "s1")).run(
        actor={"user": "plt", "role": "trainer"}, run_id="r-sh1", bundle_dir=d, leak_counts=(0, 0, 0), locked_eval_sha256=eval_sha
    )
    res_fake = TrainingController(cfg, adapters={"rented_notebook_gpu": fake}, artifact_store=LocalArtifactStoreAdapter(tmp_path / "s2")).run(
        actor={"user": "plt", "role": "trainer"}, run_id="r-sh2", bundle_dir=d, leak_counts=(0, 0, 0), locked_eval_sha256=eval_sha
    )
    assert res_rented["status"] == "completed" and res_fake["status"] == "completed"
    acc_r = [s["metrics"]["eval_accuracy"] for s in res_rented["stage_results"] if s["stage"] == "eval"][0]
    acc_f = [s["metrics"]["eval_accuracy"] for s in res_fake["stage_results"] if s["stage"] == "eval"][0]
    assert abs(acc_r - acc_f) <= float(cfg["training"]["locked_eval"]["tolerance"])
    assert res_rented["release_verified"] is True

    # Port file stays 100% provider-neutral (no Colab CLI/runtime paths)
    port_src = (SRC / "orchestrator/decision_llm/training_port.py").read_text(encoding="utf-8")
    for token in ("colab_cli", "/content", "compute_units", "--high-mem"):
        assert token not in port_src


def test_rented_notebook_adapter_feature_parses_scenarios():
    feature = pathlib.Path(__file__).resolve().parents[2] / "tests" / "acceptance" / "features" / "plt" / "36_rented_notebook_gpu_adapter.feature"
    text = feature.read_text(encoding="utf-8")
    assert "@PLT-317" in text and "@ORCH-55" in text
    scenarios = [line.strip() for line in text.splitlines() if line.strip().startswith("Scenario:")]
    assert len(scenarios) == 3


def test_rented_notebook_adapter_architect_hardening_invariants(tmp_path, monkeypatch):
    import subprocess
    from orchestrator.decision_llm.training_port import RuntimeHandle, RuntimeLost, TrainingPortError

    _, _, eval_sha = _bundle(tmp_path)
    cfg = cfg_mod.load(None, env={})

    # 1. fetch_artifacts rejects unsafe handle.run_id before creating work_root subdirectory
    runner = _FakeColabRunner(eval_sha=eval_sha)
    adapter = RentedNotebookGpuAdapter(cfg, run=runner, work_root=tmp_path / "hardening-work")
    h = adapter.provision(RuntimeSpec(run_id="r-safe", capability_class="gpu", tier_preference=("gpu_24g",), budget_ref="neutral:5"))
    bad_handle = RuntimeHandle(
        run_id="../escape-run",
        adapter_id=h.adapter_id,
        session_id=h.session_id,
        tier_class=h.tier_class,
        billing_class=h.billing_class,
        workdir=h.workdir,
    )
    with pytest.raises(ValueError):
        adapter.fetch_artifacts(bad_handle, ("metrics.json",))

    # 2. cost_snapshot at point="after" keeps wall_seconds/accelerator_seconds as None when unmeasured
    snap_after = adapter.cost_snapshot(h, "after")
    assert snap_after.measured is True
    assert snap_after.wall_seconds is None
    assert snap_after.accelerator_seconds is None
    adapter.release(h)

    # 3. release fails closed when stop exits non-zero (does not mark released or zero billing_rate)
    def _failing_stop_runner(cmd: list[str], timeout: int = 120) -> tuple[int, str, str]:
        if len(cmd) > 1 and cmd[1] == "stop":
            return 1, "", "stop rpc failed"
        return runner(cmd, timeout=timeout)

    fail_stop_adapter = RentedNotebookGpuAdapter(cfg, run=_failing_stop_runner, work_root=tmp_path / "hardening-stop")
    hs = fail_stop_adapter.provision(RuntimeSpec(run_id="r-stop", capability_class="gpu", tier_preference=("gpu_24g",), budget_ref="neutral:5"))
    rel_res = fail_stop_adapter.release(hs)
    assert rel_res["released"] is False
    assert hs.released is False
    vr = fail_stop_adapter.verify_released(hs)
    assert vr["released"] is False
    assert vr["billing_rate"] > 0.0

    # 4. _default_run maps subprocess.TimeoutExpired -> RuntimeLost and OSError -> TrainingPortError
    def _raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=["colab-cli"], timeout=5)

    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    with pytest.raises(RuntimeLost):
        RentedNotebookGpuAdapter._default_run(["colab-cli", "status"], timeout=5)

    def _raise_oserror(*args, **kwargs):
        raise OSError("binary missing")

    monkeypatch.setattr(subprocess, "run", _raise_oserror)
    with pytest.raises(TrainingPortError):
        RentedNotebookGpuAdapter._default_run(["colab-cli", "status"], timeout=5)
