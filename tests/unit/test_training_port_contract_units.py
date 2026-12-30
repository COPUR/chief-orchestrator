"""RED tests for ORCH-53 (MLT-9): Provider-agnostic TrainingPort, controller, above-port gates, and 12 ADR contract tests."""
from __future__ import annotations

import hashlib
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

import pytest

from orchestrator import config as C


def test_training_port_single_config_loader_and_rbac():
    from orchestrator.decision_llm import training_port as TP

    cfg = C.load(path=ROOT / "config/orchestrator.yaml", env={})
    rt = cfg["training"]["runtime"]
    assert isinstance(rt["attempts"], list) and len(rt["attempts"]) >= 1
    assert cfg["training"]["budget"]["allow_paid"] is False
    assert float(cfg["training"]["budget"]["neutral_units"]) > 0.0
    assert cfg["training"]["runtime"]["io_budget"]["max_reads"] >= 1
    assert TP.REQUIRED_STAGES == ("sft", "dpo", "eval", "resume")


def test_reusable_12_adapter_contract_tests_pass_on_fake_neutral_adapter(tmp_path):
    from orchestrator.decision_llm import training_port as TP

    cfg = C.load(path=ROOT / "config/orchestrator.yaml", env={})
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    train_file = bundle_dir / "train.jsonl"
    eval_file = bundle_dir / "eval_locked.jsonl"
    train_file.write_text('{"prompt":"p1","chosen":"c1","rejected":"r1"}\n', encoding="utf-8")
    eval_file.write_text('{"id":"e1","label":"pass"}\n', encoding="utf-8")

    eval_sha = hashlib.sha256(eval_file.read_bytes()).hexdigest()
    train_sha = hashlib.sha256(train_file.read_bytes()).hexdigest()
    manifest = {
        "files": [
            {"name": "train.jsonl", "sha256": train_sha, "role": "train"},
            {"name": "eval_locked.jsonl", "sha256": eval_sha, "role": "locked_eval"},
        ]
    }
    adapter_a = TP.FakeNeutralRuntimeAdapter(adapter_id="rented_notebook_gpu", accelerator="gpu", eval_score=0.91)
    adapter_b = TP.FakeNeutralRuntimeAdapter(adapter_id="generic_rented_gpu_vm", accelerator="gpu", eval_score=0.915)
    TP.verify_adapter_contract(
        adapter_a,
        adapter_b=adapter_b,
        bundle_dir=bundle_dir,
        manifest=manifest,
        locked_eval_sha256=eval_sha,
        tolerance=0.02,
    )


def test_controller_gates_above_port_triple_leak_locked_eval_and_always_release(tmp_path):
    from orchestrator.decision_llm import training_port as TP

    cfg = C.load(path=ROOT / "config/orchestrator.yaml", env={})
    adapter = TP.FakeNeutralRuntimeAdapter(adapter_id="fake_gpu", accelerator="gpu")
    store = TP.LocalArtifactStoreAdapter(tmp_path / "artifacts")
    ctrl = TP.TrainingController(cfg, adapters={"fake_gpu": adapter}, artifact_store=store)

    bundle_dir = tmp_path / "data"
    bundle_dir.mkdir()
    (bundle_dir / "train.jsonl").write_text('{"text":"clean"}\n', encoding="utf-8")
    eval_file = bundle_dir / "eval_locked.jsonl"
    eval_file.write_text('{"id":"e1"}\n', encoding="utf-8")
    eval_sha = hashlib.sha256(eval_file.read_bytes()).hexdigest()

    # RBAC fail-closed
    with pytest.raises(TP.AuthFailed):
        ctrl.run(
            actor={"user": "viewer", "role": "viewer"},
            run_id="run-rbac",
            bundle_dir=bundle_dir,
            leak_counts=(0, 0, 0),
            locked_eval_sha256=eval_sha,
            stages=("sft", "eval"),
        )
    assert adapter.provision_calls == 0

    # Triple leak gate (>0 on any of masker/secrets/extended) stops BEFORE provision
    leak_res = ctrl.run(
        actor={"user": "tr", "role": "trainer"},
        run_id="run-leak",
        bundle_dir=bundle_dir,
        leak_counts=(0, 1, 0),
        locked_eval_sha256=eval_sha,
        stages=("sft", "eval"),
    )
    assert leak_res["status"] == "refused_leak"
    assert leak_res["leak_counts"] == {"masker": 0, "secrets": 1, "extended": 0}
    assert adapter.provision_calls == 0

    # Locked-eval SHA mismatch aborts and still verifies release
    mismatch_res = ctrl.run(
        actor={"user": "tr", "role": "trainer"},
        run_id="run-sha",
        bundle_dir=bundle_dir,
        leak_counts=(0, 0, 0),
        locked_eval_sha256="0" * 64,
        stages=("sft", "eval"),
    )
    assert mismatch_res["status"] == "aborted_locked_eval_mismatch"
    assert mismatch_res["release_verified"] is True or adapter.provision_calls == 0

    # Clean end-to-end run passes gates, releases runtime, verifies release, and stores artifacts via ArtifactStorePort
    cfg["training"]["locked_eval"]["sha256"] = eval_sha
    cfg["training"]["runtime"]["attempts"] = [{"adapter": "fake_gpu", "tier": "gpu_24g"}]
    ok_res = ctrl.run(
        actor={"user": "tr", "role": "trainer"},
        run_id="run-ok",
        bundle_dir=bundle_dir,
        leak_counts=(0, 0, 0),
        locked_eval_sha256=eval_sha,
        stages=("sft", "eval"),
    )
    assert ok_res["status"] == "completed"
    assert ok_res["release_verified"] is True
    assert len(ok_res["cost_records"]) == 3
    assert store.list("run-ok")


def test_artifact_store_port_contract_put_get_list(tmp_path):
    from orchestrator.decision_llm import training_port as TP

    store = TP.LocalArtifactStoreAdapter(tmp_path / "store")
    rec = store.put("run-1", "metrics.json", b'{"acc":0.92}')
    assert rec["sha256"] == hashlib.sha256(b'{"acc":0.92}').hexdigest()
    assert store.get("run-1", "metrics.json") == b'{"acc":0.92}'
    assert "metrics.json" in store.list("run-1")
    assert store.list("missing-run") == []
    with pytest.raises(FileNotFoundError):
        store.get("run-1", "missing.json")
    with pytest.raises(ValueError):
        store.put("../escape", "x", b"1")
    with pytest.raises(ValueError):
        store.put("run-1", "../escape", b"1")


def test_training_controller_failure_branches_budget_eval_mismatch_release_verify_and_missing_cost(tmp_path):
    from orchestrator.decision_llm import training_port as TP

    cfg = C.load(path=ROOT / "config/orchestrator.yaml", env={})
    bundle_dir = tmp_path / "data"
    bundle_dir.mkdir()
    (bundle_dir / "train.jsonl").write_text('{"text":"clean"}\n', encoding="utf-8")
    eval_file = bundle_dir / "eval_locked.jsonl"
    eval_file.write_text('{"id":"e1"}\n', encoding="utf-8")
    eval_sha = hashlib.sha256(eval_file.read_bytes()).hexdigest()
    cfg["training"]["locked_eval"]["sha256"] = eval_sha

    # Paid compute refused without owner's recorded approval
    cfg["training"]["runtime"]["attempts"] = [{"adapter": "paid_vm", "tier": "gpu_24g"}]
    cfg["training"]["runtime"]["adapters"]["paid_vm"] = {"accelerator": "gpu", "billing_class": "paid"}
    paid_adapter = TP.FakeNeutralRuntimeAdapter(adapter_id="paid_vm", accelerator="gpu")
    ctrl_paid = TP.TrainingController(cfg, adapters={"paid_vm": paid_adapter}, artifact_store=TP.LocalArtifactStoreAdapter(tmp_path / "s1"))
    with pytest.raises(TP.BudgetRefused):
        ctrl_paid.run(actor={"user": "tr", "role": "trainer"}, run_id="r-paid", bundle_dir=bundle_dir, leak_counts=(0, 0, 0), locked_eval_sha256=eval_sha)
    assert paid_adapter.provision_calls == 0

    # End-of-stage eval SHA corruption aborts & still verifies release
    cfg["training"]["runtime"]["attempts"] = [{"adapter": "bad_eval", "tier": "gpu_24g"}]
    bad_eval = TP.FakeNeutralRuntimeAdapter(adapter_id="bad_eval", corrupt_eval_sha="bad" * 16)
    ctrl_bad_eval = TP.TrainingController(cfg, adapters={"bad_eval": bad_eval}, artifact_store=TP.LocalArtifactStoreAdapter(tmp_path / "s2"))
    res_bad = ctrl_bad_eval.run(actor={"user": "tr", "role": "trainer"}, run_id="r-bad-sha", bundle_dir=bundle_dir, leak_counts=(0, 0, 0), locked_eval_sha256=eval_sha)
    assert res_bad["status"] == "aborted_locked_eval_mismatch" and res_bad["release_verified"] is True

    # Failed release verification + missing cost points stay None / measured=False
    cfg["training"]["runtime"]["attempts"] = [{"adapter": "bad_rel", "tier": "gpu_24g"}]
    bad_rel = TP.FakeNeutralRuntimeAdapter(adapter_id="bad_rel", fail_verify_released=True, missing_cost_points={"after"})
    ctrl_rel = TP.TrainingController(cfg, adapters={"bad_rel": bad_rel}, artifact_store=TP.LocalArtifactStoreAdapter(tmp_path / "s3"))
    res_rel = ctrl_rel.run(actor={"user": "tr", "role": "trainer"}, run_id="r-rel", bundle_dir=bundle_dir, leak_counts=(0, 0, 0), locked_eval_sha256=eval_sha)
    assert res_rel["status"] == "failed_release_verification" and res_rel["release_verified"] is False
    after_cost = [c for c in res_rel["cost_records"] if c["point"] == "after"][0]
    assert after_cost["measured"] is False and after_cost["neutral_units"] is None

    # CapacityUnavailable & AuthFailed errors propagate typed
    cap_err = TP.FakeNeutralRuntimeAdapter(adapter_id="cap", inject_capacity_error=True)
    with pytest.raises(TP.CapacityUnavailable):
        cap_err.provision(TP.RuntimeSpec("r1", "gpu", ("gpu_24g",), "neutral:5"))
    auth_err = TP.FakeNeutralRuntimeAdapter(adapter_id="auth", inject_auth_error=True)
    with pytest.raises(TP.AuthFailed):
        auth_err.provision(TP.RuntimeSpec("r2", "gpu", ("gpu_24g",), "neutral:5"))


def test_training_port_feature_parses_scenarios():
    feature = ROOT / "tests" / "acceptance" / "features" / "plt" / "34_provider_agnostic_training_port.feature"
    text = feature.read_text(encoding="utf-8")
    assert "@PLT-310" in text and "@ORCH-53" in text
    scenarios = [line.strip() for line in text.splitlines() if line.strip().startswith("Scenario:")]
    assert len(scenarios) == 4
