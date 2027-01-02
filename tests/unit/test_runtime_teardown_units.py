"""Red-first TDD tests for ORCH-39 ([DM-SOV 5/14]): Automatic teardown with verified deletion.

Trace: ORCH-39 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-39
Gherkin: features/backlog/orch_39.feature
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import pathlib
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
import yaml
from temporalio.client import WorkflowFailureError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import config as cfg_mod
from orchestrator import workflow_versioning

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "orch_39.feature"


def test_orch_39_gherkin_feature_parses_with_traceability():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/orch_39.feature missing"
    doc = Parser().parse(FEATURE_PATH.read_text(encoding="utf-8"))
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@ORCH-39", "@UC-ORCH-BACKLOG", "@ORCH-FS-BACKLOG", "@ORCH-F-39"} <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 5


def test_single_loader_runtime_teardown_defaults_env_and_fail_closed_validation(tmp_path):
    cfg = cfg_mod.load(None, env={})
    rt = cfg["runtime_teardown"]
    assert rt["enabled"] is True
    assert rt["require_zero_remaining_files"] is True
    assert rt["overwrite_passes"] == 1
    assert rt["activity_timeout_s"] == 120
    assert rt["retry_max_attempts"] == 3
    assert rt["evidence_dir"].endswith("var/decision-llm/teardown-evidence")
    assert rt["staging_root"].endswith("var/decision-llm/ephemeral-staging")
    assert rt["audit_log"].endswith("var/decision-llm/runtime-teardown-audit.jsonl")
    assert rt["io_budget"]["max_network_calls"] == 0

    cfg_env = cfg_mod.load(
        None,
        env={
            "CHIEF_RUNTIME_TEARDOWN_EVIDENCE_DIR": str(tmp_path / "ev"),
            "CHIEF_RUNTIME_TEARDOWN_STAGING_ROOT": str(tmp_path / "stg"),
            "CHIEF_RUNTIME_TEARDOWN_AUDIT_LOG": str(tmp_path / "aud.jsonl"),
        },
    )
    assert cfg_env["runtime_teardown"]["evidence_dir"] == str(tmp_path / "ev")
    assert cfg_env["runtime_teardown"]["staging_root"] == str(tmp_path / "stg")
    assert cfg_env["runtime_teardown"]["audit_log"] == str(tmp_path / "aud.jsonl")

    invalid_patches = [
        ({"runtime_teardown": {"require_zero_remaining_files": False}}, "require_zero_remaining_files"),
        ({"runtime_teardown": {"overwrite_passes": 0}}, "overwrite_passes"),
        ({"runtime_teardown": {"activity_timeout_s": 0}}, "activity_timeout_s"),
        ({"runtime_teardown": {"retry_max_attempts": 0}}, "retry_max_attempts"),
        ({"runtime_teardown": {"io_budget": {"max_network_calls": 1}}}, "max_network_calls"),
    ]
    for patch, match in invalid_patches:
        bad = tmp_path / f"bad-{hashlib.sha1(json.dumps(patch, sort_keys=True).encode()).hexdigest()[:8]}.yaml"
        bad.write_text(yaml.safe_dump(patch), encoding="utf-8")
        with pytest.raises(cfg_mod.ConfigError, match=match):
            cfg_mod.load(path=bad, env={})


def test_temporal_workflow_happy_and_failure_paths_always_teardown_and_verify_zero_files(tmp_path):
    from orchestrator.decision_llm import runtime_teardown as RT

    cfg = cfg_mod.load(None, env={})
    cfg["runtime_teardown"]["staging_root"] = str(tmp_path / "staging")
    cfg["runtime_teardown"]["evidence_dir"] = str(tmp_path / "evidence")
    cfg["runtime_teardown"]["audit_log"] = str(tmp_path / "teardown-audit.jsonl")

    backend = RT.InMemoryEphemeralRuntimeAdapter()
    RT.configure_runtime_adapter(backend)

    async def _exercise() -> None:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            task_queue = f"chief-plt-teardown-test-{uuid.uuid4().hex[:8]}"
            with ThreadPoolExecutor(max_workers=4) as pool:
                async with Worker(
                    env.client,
                    task_queue=task_queue,
                    workflows=[RT.SovereignEphemeralRunWorkflow],
                    activities=[
                        RT.stage_and_execute_ephemeral_run_activity,
                        RT.teardown_ephemeral_runtime_activity,
                        RT.verify_zero_remaining_files_activity,
                    ],
                    activity_executor=pool,
                ):
                    # 1. Happy path: stages files on local + remote, runs workload, finally tears down & verifies 0 files
                    res_ok = await env.client.execute_workflow(
                        RT.SovereignEphemeralRunWorkflow.run,
                        {
                            "cfg": cfg,
                            "run_id": "sov-run-happy-01",
                            "session_name": "sess-happy-01",
                            "actor": {"user": "trainer-1", "role": "trainer"},
                            "staged_files": {
                                "masked_train.jsonl": '{"id":"1","label":"approve"}\n',
                                "adapter_cfg.json": '{"lora_r":16}\n',
                            },
                            "simulate_workload_failure": False,
                        },
                        id="/plt/runtime-teardown/dm-sovereignty/mvp-1/verified-deletion/v01/happy-run",
                        task_queue=task_queue,
                    )
                    assert res_ok["workload_status"] == "succeeded"
                    assert res_ok["teardown"]["session_stopped"] is True
                    assert res_ok["verification"]["verified_deleted"] is True
                    assert res_ok["verification"]["remaining_remote_files"] == []
                    assert res_ok["verification"]["remaining_local_files"] == []
                    evidence_file = pathlib.Path(res_ok["verification"]["evidence_path"])
                    assert evidence_file.is_file()
                    saved_ev = json.loads(evidence_file.read_text(encoding="utf-8"))
                    assert saved_ev["remaining_total"] == 0
                    assert saved_ev["run_id"] == "sov-run-happy-01"
                    assert not (tmp_path / "staging" / "sov-run-happy-01").exists()
                    assert backend.list_remote_files("sess-happy-01") == []
                    assert "sess-happy-01" in backend.stopped_sessions

                    # 2. Workload failure path: workload raises error, finally STILL tears down, verifies 0 files, saves evidence
                    with pytest.raises(WorkflowFailureError):
                        await env.client.execute_workflow(
                            RT.SovereignEphemeralRunWorkflow.run,
                            {
                                "cfg": cfg,
                                "run_id": "sov-run-fail-02",
                                "session_name": "sess-fail-02",
                                "actor": {"user": "trainer-1", "role": "trainer"},
                                "staged_files": {
                                    "masked_train.jsonl": '{"id":"2","label":"reject"}\n',
                                },
                                "simulate_workload_failure": True,
                            },
                            id="/plt/runtime-teardown/dm-sovereignty/mvp-1/verified-deletion/v01/fail-run",
                            task_queue=task_queue,
                        )

                    fail_ev_path = tmp_path / "evidence" / "sov-run-fail-02.teardown-evidence.json"
                    assert fail_ev_path.is_file(), "finally block must persist deletion evidence even when workload fails"
                    fail_ev = json.loads(fail_ev_path.read_text(encoding="utf-8"))
                    assert fail_ev["verified_deleted"] is True
                    assert fail_ev["remaining_total"] == 0
                    assert fail_ev["workload_failed"] is True
                    assert not (tmp_path / "staging" / "sov-run-fail-02").exists()
                    assert backend.list_remote_files("sess-fail-02") == []
                    assert "sess-fail-02" in backend.stopped_sessions

    try:
        asyncio.run(asyncio.wait_for(_exercise(), timeout=30.0))
    finally:
        RT.configure_runtime_adapter(None)

    # Verify workflow passes AST determinism guard
    wf_src = (ROOT / "src" / "orchestrator" / "decision_llm" / "runtime_teardown.py").read_text(encoding="utf-8")
    diff_res = workflow_versioning.check_workflow_diff("runtime_teardown.py", "", wf_src)
    assert diff_res["ok"] is True, diff_res["violations"]


def test_residual_files_fail_closed_and_idempotent_replay_preserves_single_evidence(tmp_path):
    from orchestrator.decision_llm import runtime_teardown as RT

    cfg = cfg_mod.load(None, env={})
    cfg["runtime_teardown"]["staging_root"] = str(tmp_path / "staging")
    cfg["runtime_teardown"]["evidence_dir"] = str(tmp_path / "evidence")
    cfg["runtime_teardown"]["audit_log"] = str(tmp_path / "audit.jsonl")
    lead = {"user": "owner-lead", "role": "lead"}

    # 1. Residual remote or local file causes verify_deletion to fail closed
    stuck_adapter = RT.InMemoryEphemeralRuntimeAdapter(undeletable_remote_files={"sess-stuck": ["ghost_weights.bin"]})
    local_run_dir = tmp_path / "staging" / "run-stuck"
    local_run_dir.mkdir(parents=True, exist_ok=True)
    (local_run_dir / "leftover.tmp").write_text("residual", encoding="utf-8")

    RT.teardown_runtime_and_storage(
        cfg,
        run_id="run-stuck",
        session_name="sess-stuck",
        actor=lead,
        adapter=stuck_adapter,
    )
    # Re-inject a local leftover after teardown to prove post-run check catches both remote and local survivors
    local_run_dir.mkdir(parents=True, exist_ok=True)
    (local_run_dir / "leftover.tmp").write_text("residual", encoding="utf-8")

    with pytest.raises(RT.RuntimeDeletionIncompleteError) as exc_res:
        RT.verify_zero_remaining_files(
            cfg,
            run_id="run-stuck",
            session_name="sess-stuck",
            actor=lead,
            adapter=stuck_adapter,
        )
    assert exc_res.value.reason_code == "residual_files_remaining"
    assert exc_res.value.remaining_count == 2

    # 2. Clean teardown + idempotent verification replay
    clean_adapter = RT.InMemoryEphemeralRuntimeAdapter()
    clean_adapter.stage_remote_files("sess-idem", {"batch.jsonl": "{}\n"})
    clean_local = tmp_path / "staging" / "run-idem"
    clean_local.mkdir(parents=True, exist_ok=True)
    (clean_local / "batch.jsonl").write_text("{}\n", encoding="utf-8")

    td1 = RT.teardown_runtime_and_storage(
        cfg,
        run_id="run-idem",
        session_name="sess-idem",
        actor=lead,
        adapter=clean_adapter,
    )
    assert td1["session_stopped"] is True
    assert td1["local_files_wiped"] == 1

    v1 = RT.verify_zero_remaining_files(
        cfg,
        run_id="run-idem",
        session_name="sess-idem",
        actor=lead,
        adapter=clean_adapter,
    )
    assert v1["verified_deleted"] is True
    assert v1["idempotent_replay"] is False

    v2 = RT.verify_zero_remaining_files(
        cfg,
        run_id="run-idem",
        session_name="sess-idem",
        actor=lead,
        adapter=clean_adapter,
    )
    assert v2["verified_deleted"] is True
    assert v2["idempotent_replay"] is True
    assert v2["evidence_sha256"] == v1["evidence_sha256"]

    events = RT.read_and_verify_audit_chain(cfg["runtime_teardown"]["audit_log"])
    verified_events = [e for e in events if e["event"] == "deletion_verified" and e["run_id"] == "run-idem"]
    assert len(verified_events) == 1
    failed_events = [e for e in events if e["event"] == "deletion_verification_failed" and e["run_id"] == "run-stuck"]
    assert len(failed_events) == 1


def test_rbac_path_traversal_io_budget_colab_adapter_and_audit_tamper_detection(tmp_path):
    from orchestrator.decision_llm import runtime_teardown as RT

    cfg = cfg_mod.load(None, env={})
    cfg["runtime_teardown"]["staging_root"] = str(tmp_path / "staging")
    cfg["runtime_teardown"]["evidence_dir"] = str(tmp_path / "evidence")
    audit_path = tmp_path / "sec-audit.jsonl"
    cfg["runtime_teardown"]["audit_log"] = str(audit_path)

    adapter = RT.InMemoryEphemeralRuntimeAdapter()

    # Unprivileged actors denied across teardown and verify
    for bad_actor in (None, {"user": "v", "role": "viewer"}, {"user": "rm", "role": "release-manager"}):
        with pytest.raises(PermissionError):
            RT.teardown_runtime_and_storage(
                cfg, run_id="r1", session_name="s1", actor=bad_actor, adapter=adapter
            )
        with pytest.raises(PermissionError):
            RT.verify_zero_remaining_files(
                cfg, run_id="r1", session_name="s1", actor=bad_actor, adapter=adapter
            )

    # Unsafe run_id path traversal rejected fail-closed
    for bad_run_id in ("", "../escape", "a/b", ".."):
        with pytest.raises(ValueError, match="run_id"):
            RT.teardown_runtime_and_storage(
                cfg,
                run_id=bad_run_id,
                session_name="s1",
                actor={"user": "owner-lead", "role": "lead"},
                adapter=adapter,
            )

    # ColabCliTeardownAdapter wraps OS/CLI calls behind adapter with zero residual listing
    cli_calls: list[list[str]] = []

    def fake_cli_run(cmd, timeout=60):
        cli_calls.append(list(cmd))
        if "exec" in cmd and "rm -rf" in " ".join(cmd):
            return 0, "wiped", ""
        if "stop" in cmd:
            return 0, "stopped", ""
        if "list-files" in cmd:
            return 0, "[]", ""
        return 0, "", ""

    colab_td = RT.ColabCliTeardownAdapter(cli_bin="/usr/local/bin/colab", run=fake_cli_run)
    colab_td.wipe_remote_storage("sess-colab-1")
    assert colab_td.stop_session("sess-colab-1") is True
    assert colab_td.list_remote_files("sess-colab-1") == []
    assert len(cli_calls) == 3

    # I/O budget overrun fails closed
    cfg["runtime_teardown"]["io_budget"]["max_writes"] = 0
    with pytest.raises(RT.RuntimeDeletionIncompleteError) as exc_budget:
        RT.verify_zero_remaining_files(
            cfg,
            run_id="run-budget",
            session_name="sess-budget",
            actor={"user": "owner-lead", "role": "lead"},
            adapter=adapter,
        )
    assert exc_budget.value.reason_code == "io_budget_exceeded"

    # Audit chain tamper detection
    cfg["runtime_teardown"]["io_budget"]["max_writes"] = 4
    RT.verify_zero_remaining_files(
        cfg,
        run_id="run-chain",
        session_name="sess-chain",
        actor={"user": "owner-lead", "role": "lead"},
        adapter=adapter,
    )
    lines = audit_path.read_text(encoding="utf-8").splitlines()
    forged = json.loads(lines[0])
    forged["remaining_total"] = 99
    lines[0] = json.dumps(forged, sort_keys=True)
    audit_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(RT.RuntimeTeardownError, match="audit chain broken"):
        RT.read_and_verify_audit_chain(audit_path)
