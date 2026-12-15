"""RED unit tests for ORCH-17: TrainingPort, ColabCliAdapter (Pro+ background, A100->L4/T4 fallback, budget cap, stop in finally) & FakeTrainingAdapter."""
import hashlib
import pathlib
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

import pytest

from orchestrator import config as C
from orchestrator.decision_llm import activities, masking, store, training


def _make_verified_dataset(tmp_path):
    rec = store.make_record(
        record_id="dec-2026-12-15-000101",
        recorded_at="2026-12-15T05:00:00+04:00",
        decision_type="card_readiness",
        subject={"card_ref": "ORCH-17", "pr_ref": "COPUR/chief-orchestrator#15", "head_sha": "abc1234", "chief": "PLT"},
        inputs={"facts": {"ci": "green"}, "card_summary": "Ready", "rules_in_force": ["r1"], "retrieved_precedents": []},
        advice={},
        decision={"taken": "ready", "taken_by": "rules", "taken_at": "2026-12-15T05:01:00+04:00"},
        rationale="All checks present",
    )
    masked, _ = masking.mask_record(rec)
    return masking.export_masked_dataset([masked], tmp_path / "exports")


def test_fake_training_adapter_lifecycle_budget_and_stop_in_finally(tmp_path):
    c = C.load(env={})
    ds = _make_verified_dataset(tmp_path)
    adapter = training.FakeTrainingAdapter(c["training"])
    budget = adapter.check_budget()
    assert budget.balance_units >= c["training"]["colab"]["min_balance_units"]

    job = training.TrainingJob(
        run_id="run-001",
        dataset_path=ds["jsonl_path"],
        manifest_path=ds["manifest_path"],
        base_model="Qwen3.5-9B",
        estimated_units=16.0,
    )
    trainer = {"user": "trainer-1", "role": "trainer"}
    with pytest.raises(PermissionError):
        adapter.run_training(job, actor={"user": "orch-1", "role": "orchestrator"})
    res = activities.run_training_activity(c, actor=trainer, job=job, adapter=adapter)
    assert res.status == "succeeded"
    assert res.gpu_used == "A100"
    assert res.units_used == 16.0
    assert adapter.stopped_sessions == [res.session_name]
    assert adapter.fetch_artifacts("run-001")["exists"] is True

    # Timeout/failure still runs stop in finally
    adapter_fail = training.FakeTrainingAdapter(c["training"], simulate_failure="timeout")
    with pytest.raises(training.TrainingTimeoutError):
        adapter_fail.run_training(job, actor=trainer)
    assert len(adapter_fail.stopped_sessions) == 1


def test_colab_cli_adapter_constructs_pro_plus_commands_checks_budget_and_stops_in_finally(tmp_path):
    c = C.load(env={"CHIEF_TRAINING_ADAPTER": "colab_cli"})
    ds = _make_verified_dataset(tmp_path)
    calls = []

    def fake_run(cmd, timeout=60, env=None):
        calls.append(cmd)
        sub = cmd[1] if len(cmd) > 1 else ""
        if sub == "usage":
            return 0, '{"balance": 88.5, "monthly_used": 10.0, "rates": {"A100": 5.4, "L4": 1.6, "T4": 1.2}}', ""
        if sub == "new" and "A100" in cmd:
            return 1, "", "A100 unavailable"
        if sub == "new" and "L4" in cmd:
            return 0, '{"session": "orch-decision-llm-run-002", "status": "running"}', ""
        if sub == "exec":
            return 0, '{"state": "completed", "units_used": 6.4, "token": "ya29.secret_should_mask"}', ""
        return 0, "ok", ""

    adapter = training.ColabCliAdapter(c["training"], run=fake_run, artifact_dir=tmp_path / "artifacts")
    job = training.TrainingJob(
        run_id="run-002",
        dataset_path=ds["jsonl_path"],
        manifest_path=ds["manifest_path"],
        base_model="Qwen3.5-9B",
        estimated_units=12.0,
    )
    trainer = {"user": "trainer-1", "role": "trainer"}
    res = adapter.run_training(job, actor=trainer)
    assert res.gpu_used == "L4"  # A100 fallback -> L4
    assert res.units_used == 6.4
    assert "ya29.secret_should_mask" not in res.log_excerpt
    assert any(cmd[1] == "usage" for cmd in calls)
    assert any(cmd[1] == "upload" for cmd in calls)
    assert any(cmd[1] == "download" for cmd in calls)
    assert calls[-1][1] == "stop"
    assert adapter.fetch_artifacts("run-002")["exists"] is True

    # Timeout during exec maps to TrainingTimeoutError and logs failed stop retries without crashing
    def timeout_run(cmd, timeout=60, env=None):
        sub = cmd[1] if len(cmd) > 1 else ""
        if sub == "usage":
            return 0, '{"balance": 88.5, "monthly_used": 10.0}', ""
        if sub == "exec":
            raise subprocess.TimeoutExpired(cmd, timeout)
        if sub == "stop":
            return 1, "", "stop failed"
        return 0, "ok", ""

    adapter_to = training.ColabCliAdapter(c["training"], run=timeout_run, artifact_dir=tmp_path / "artifacts_to")
    with pytest.raises(training.TrainingTimeoutError):
        adapter_to.run_training(job, actor=trainer)

    # Budget refusal when monthly cap would be exceeded -> no VM started
    calls.clear()

    def low_budget_run(cmd, timeout=60, env=None):
        calls.append(cmd)
        return 0, '{"balance": 4.0, "monthly_used": 95.0}', ""

    adapter_low = training.ColabCliAdapter(c["training"], run=low_budget_run, artifact_dir=tmp_path / "artifacts2")
    with pytest.raises(training.TrainingBudgetError):
        adapter_low.run_training(job, actor=trainer)
    assert all(cmd[1] == "usage" for cmd in calls)

    # Unverified / tampered dataset manifest refused before calling Colab
    bad_ds = dict(ds)
    pathlib.Path(bad_ds["jsonl_path"]).write_text('{"tampered": true}\n')
    with pytest.raises(training.TrainingInputError):
        adapter.run_training(
            training.TrainingJob(
                run_id="run-003",
                dataset_path=bad_ds["jsonl_path"],
                manifest_path=bad_ds["manifest_path"],
                base_model="Qwen3.5-9B",
                estimated_units=5.0,
            ),
            actor=trainer,
        )
