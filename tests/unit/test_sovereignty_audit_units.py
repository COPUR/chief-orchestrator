"""Red-first TDD unit and journey tests for ORCH-40 ([DM-SOV 6/14]):
Access and transfer audit logs kept by us in our own append-only AAA audit store.

Trace: ORCH-40 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-40
Gherkin: features/backlog/orch_40.feature
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import pathlib
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
import yaml
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import config as cfg_mod

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "orch_40.feature"


def test_orch_40_gherkin_feature_parses_with_traceability():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/orch_40.feature missing"
    doc = Parser().parse(FEATURE_PATH.read_text(encoding="utf-8"))
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@ORCH-40", "@UC-ORCH-BACKLOG", "@ORCH-FS-BACKLOG", "@ORCH-F-40"} <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4


def test_single_loader_sovereignty_audit_defaults_env_and_fail_closed_validation(tmp_path):
    cfg = cfg_mod.load(None, env={})
    sa = cfg["sovereignty_audit"]
    assert sa["enabled"] is True
    assert sa["retention_days"] == 365
    assert sa["max_query_limit"] == 200
    assert sa["required_steps"] == ["access", "upload", "download", "teardown"]
    assert sa["store_file"].endswith("var/decision-llm/sovereignty-aaa-audit.jsonl")
    assert sa["io_budget"]["max_network_calls"] == 0

    custom_store = tmp_path / "aaa" / "sovereignty-audit.jsonl"
    cfg_env = cfg_mod.load(
        None,
        env={
            "CHIEF_SOVEREIGNTY_AUDIT_STORE_FILE": str(custom_store),
            "CHIEF_SOVEREIGNTY_AUDIT_RETENTION_DAYS": "730",
            "CHIEF_SOVEREIGNTY_AUDIT_MAX_QUERY_LIMIT": "100",
        },
    )
    assert cfg_env["sovereignty_audit"]["store_file"] == str(custom_store)
    assert cfg_env["sovereignty_audit"]["retention_days"] == 730
    assert cfg_env["sovereignty_audit"]["max_query_limit"] == 100

    with pytest.raises(cfg_mod.ConfigError, match="CHIEF_SOVEREIGNTY_AUDIT_RETENTION_DAYS"):
        cfg_mod.load(None, env={"CHIEF_SOVEREIGNTY_AUDIT_RETENTION_DAYS": "not-an-int"})

    with pytest.raises(cfg_mod.ConfigError, match="CHIEF_SOVEREIGNTY_AUDIT_MAX_QUERY_LIMIT"):
        cfg_mod.load(None, env={"CHIEF_SOVEREIGNTY_AUDIT_MAX_QUERY_LIMIT": "bad"})

    invalid_patches = [
        ({"sovereignty_audit": {"enabled": False}}, "sovereignty_audit.enabled"),
        ({"sovereignty_audit": {"retention_days": 7}}, "retention_days"),
        ({"sovereignty_audit": {"max_query_limit": 0}}, "max_query_limit"),
        ({"sovereignty_audit": {"max_query_limit": 5000}}, "max_query_limit"),
        ({"sovereignty_audit": {"store_file": "   "}}, "store_file"),
        ({"sovereignty_audit": {"required_steps": ["access", "teardown"]}}, "required_steps"),
        ({"sovereignty_audit": {"io_budget": {"max_reads": 0}}}, "max_reads"),
        ({"sovereignty_audit": {"io_budget": {"max_network_calls": 1}}}, "max_network_calls"),
    ]
    for patch, match in invalid_patches:
        bad = tmp_path / f"bad-{hashlib.sha1(json.dumps(patch, sort_keys=True).encode()).hexdigest()[:8]}.yaml"
        bad.write_text(yaml.safe_dump(patch), encoding="utf-8")
        with pytest.raises(cfg_mod.ConfigError, match=match):
            cfg_mod.load(path=bad, env={})


def test_end_to_end_journey_records_access_upload_download_teardown_locally_with_actor_time_and_hash(tmp_path):
    """Journey acceptance test: full lifecycle (access -> upload -> download -> teardown) writes local AAA entries."""
    from orchestrator.decision_llm import runtime_sovereignty as RS
    from orchestrator.decision_llm import runtime_teardown as RT
    from orchestrator.decision_llm import sovereignty_audit as SA
    from orchestrator.decision_llm import training as TR

    cfg = cfg_mod.load(None, env={})
    aaa_log = tmp_path / "sovereignty-aaa-audit.jsonl"
    cfg["sovereignty_audit"]["store_file"] = str(aaa_log)
    cfg["runtime_sovereignty"]["audit_log"] = str(tmp_path / "rs-audit.jsonl")
    cfg["runtime_teardown"]["staging_root"] = str(tmp_path / "staging")
    cfg["runtime_teardown"]["evidence_dir"] = str(tmp_path / "evidence")
    cfg["runtime_teardown"]["audit_log"] = str(tmp_path / "rt-audit.jsonl")
    cfg["training"]["colab"]["artifact_dir"] = str(tmp_path / "artifacts")

    trainer = {"user": "trainer-ops", "role": "trainer"}
    lead = {"user": "owner-lead", "role": "lead"}
    run_id = "dm-sov-journey-40"

    # Prepare masked dataset + manifest on local disk
    ds_path = tmp_path / "masked_decisions.jsonl"
    ds_bytes = b'{"record_id":"r1","decision":"approve","rationale":"all gates green"}\n'
    ds_path.write_bytes(ds_bytes)
    ds_sha = hashlib.sha256(ds_bytes).hexdigest()
    mf_path = tmp_path / "masked_decisions.manifest.json"
    mf_path.write_text(json.dumps({"sha256": ds_sha, "records": 1}), encoding="utf-8")

    # 1. Access step via runtime_sovereignty.verify_and_gate_runtime
    compliant_snapshot = {
        "dedicated": True,
        "project_id": cfg["runtime_sovereignty"]["dedicated_project_id"],
        "region": "eu-west-1",
        "sharing": "owner_only",
        "public_access": False,
        "principals": [{"id": "owner-principal", "role": "owner"}],
        "mfa_verified": True,
        "auth_method": "hardware_key_mfa",
    }
    access_res = RS.verify_and_gate_runtime(
        cfg,
        runtime_snapshot=compliant_snapshot,
        actor=trainer,
        run_id=run_id,
    )
    assert access_res["allowed"] is True

    # 2 & 3. Upload + Download steps via ColabCliAdapter with sovereign audit hook & scripted CLI
    adapter_bytes = b"GGUF-ADAPTER-WEIGHTS-V1"
    expected_adapter_sha = hashlib.sha256(adapter_bytes).hexdigest()

    def scripted_colab_cli(cmd, timeout=120, env=None):
        if "usage" in cmd:
            return 0, json.dumps({"balance": 90.0, "monthly_used": 5.0}), ""
        if "new" in cmd:
            return 0, "created", ""
        if "upload" in cmd:
            return 0, "uploaded", ""
        if "exec" in cmd:
            return 0, json.dumps({"units_used": 4.5}), ""
        if "download" in cmd:
            dest = pathlib.Path(cmd[-1])
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(adapter_bytes)
            return 0, "downloaded", ""
        if "stop" in cmd:
            return 0, "stopped", ""
        return 0, "", ""

    colab_adapter = TR.ColabCliAdapter(
        cfg["training"],
        run=scripted_colab_cli,
        sovereignty_cfg=cfg,
    )
    job = TR.TrainingJob(
        run_id=run_id,
        dataset_path=str(ds_path),
        manifest_path=str(mf_path),
        base_model="Qwen3.5-9B",
        estimated_units=5.0,
    )
    train_res = colab_adapter.run_training(job, actor=trainer)
    assert train_res.status == "succeeded"

    # 4. Teardown + zero-file verification via Temporal SovereignEphemeralRunWorkflow
    backend = RT.InMemoryEphemeralRuntimeAdapter()
    RT.configure_runtime_adapter(backend)

    async def _run_teardown_wf() -> None:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            tq = f"chief-plt-aaa-{uuid.uuid4().hex[:8]}"
            with ThreadPoolExecutor(max_workers=4) as pool:
                async with Worker(
                    env.client,
                    task_queue=tq,
                    workflows=[RT.SovereignEphemeralRunWorkflow],
                    activities=[
                        RT.stage_and_execute_ephemeral_run_activity,
                        RT.teardown_ephemeral_runtime_activity,
                        RT.verify_zero_remaining_files_activity,
                    ],
                    activity_executor=pool,
                ):
                    await env.client.execute_workflow(
                        RT.SovereignEphemeralRunWorkflow.run,
                        {
                            "cfg": cfg,
                            "run_id": run_id,
                            "session_name": train_res.session_name,
                            "actor": trainer,
                            "staged_files": {"masked_decisions.jsonl": ds_bytes.decode("utf-8")},
                            "simulate_workload_failure": False,
                        },
                        id="/plt/sovereignty-audit/dm-sovereignty/mvp-1/aaa-journey/v01/run",
                        task_queue=tq,
                    )

    try:
        asyncio.run(asyncio.wait_for(_run_teardown_wf(), timeout=30.0))
    finally:
        RT.configure_runtime_adapter(None)

    # Assert local append-only AAA audit store exists and passes full hash-chain + completeness verification
    assert aaa_log.is_file(), "Local sovereignty AAA audit store file must exist on disk"
    verification = SA.verify_audit_store(cfg, actor=lead)
    assert verification["ok"] is True
    assert verification["entry_count"] == 4

    completeness = SA.assert_run_lifecycle_complete(cfg, run_id=run_id, actor=lead)
    assert completeness["complete"] is True
    assert completeness["steps_present"] == ["access", "upload", "download", "teardown"]

    queried = SA.query_run_audit_entries(cfg, run_id=run_id, actor=lead, limit=20)
    entries = queried["entries"]
    assert [e["step"] for e in entries] == ["access", "upload", "download", "teardown"]
    for idx, entry in enumerate(entries):
        assert entry["run_id"] == run_id
        assert entry["actor"] == "trainer-ops"
        assert entry["actor_role"] == "trainer"
        assert entry["timestamp_utc"].endswith("Z")
        assert len(entry["content_sha256"]) == 64
        assert len(entry["entry_sha256"]) == 64
        expected_prev = SA.GENESIS_HASH if idx == 0 else entries[idx - 1]["entry_sha256"]
        assert entry["prev_entry_sha256"] == expected_prev

    assert entries[0]["content_sha256"] == access_res["attestation_sha256"]
    assert entries[1]["content_sha256"] == ds_sha
    assert entries[2]["content_sha256"] == expected_adapter_sha


def test_negative_invalid_inputs_tamper_incomplete_lifecycle_and_idempotency(tmp_path):
    from orchestrator.decision_llm import sovereignty_audit as SA

    cfg = cfg_mod.load(None, env={})
    aaa_log = tmp_path / "aaa.jsonl"
    cfg["sovereignty_audit"]["store_file"] = str(aaa_log)
    lead = {"user": "owner-lead", "role": "lead"}
    good_hash = hashlib.sha256(b"payload-1").hexdigest()

    # Invalid step, bad run_id, bad content hash, or negative byte_count fail closed with 0 partial writes
    with pytest.raises(SA.SovereigntyAuditError, match="step"):
        SA.record_sovereignty_event(
            cfg,
            run_id="run-neg-1",
            step="exfiltrate",
            actor=lead,
            content_sha256=good_hash,
            target="colab://sess-1",
        )
    with pytest.raises(SA.SovereigntyAuditError, match="content_sha256"):
        SA.record_sovereignty_event(
            cfg,
            run_id="run-neg-1",
            step="upload",
            actor=lead,
            content_sha256="not-a-sha256",
            target="colab://sess-1",
        )
    with pytest.raises(SA.SovereigntyAuditError, match="run_id"):
        SA.record_sovereignty_event(
            cfg,
            run_id="../bad",
            step="access",
            actor=lead,
            content_sha256=good_hash,
            target="colab://sess-1",
        )
    with pytest.raises(SA.SovereigntyAuditError, match="byte_count"):
        SA.record_sovereignty_event(
            cfg,
            run_id="run-neg-1",
            step="upload",
            actor=lead,
            content_sha256=good_hash,
            target="colab://sess-1",
            byte_count=-5,
        )
    assert not aaa_log.exists(), "Rejected invalid inputs must write zero partial state"

    # Idempotency: duplicate (run_id, step, outcome, content_sha256) returns original entry without appending
    first = SA.record_sovereignty_event(
        cfg,
        run_id="run-idem-40",
        step="upload",
        actor=lead,
        content_sha256=good_hash,
        target="masked_decisions.jsonl",
        byte_count=128,
    )
    assert first["idempotent_replay"] is False
    second = SA.record_sovereignty_event(
        cfg,
        run_id="run-idem-40",
        step="upload",
        actor=lead,
        content_sha256=good_hash,
        target="masked_decisions.jsonl",
        byte_count=128,
    )
    assert second["idempotent_replay"] is True
    assert second["entry"]["entry_sha256"] == first["entry"]["entry_sha256"]
    assert len(aaa_log.read_text(encoding="utf-8").splitlines()) == 1

    # Incomplete lifecycle fails closed when required steps are missing
    with pytest.raises(SA.SovereigntyAuditError, match="missing required sovereignty audit steps"):
        SA.assert_run_lifecycle_complete(cfg, run_id="run-idem-40", actor=lead)

    # Tampered hash chain fails closed
    lines = aaa_log.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[0])
    tampered["byte_count"] = 999999
    aaa_log.write_text(json.dumps(tampered, sort_keys=True) + "\n", encoding="utf-8")
    with pytest.raises(SA.SovereigntyAuditError, match="hash chain broken"):
        SA.verify_audit_store(cfg, actor=lead)


def test_rbac_bounded_query_no_hot_path_scan_and_io_budget_gates(tmp_path, monkeypatch):
    from orchestrator.decision_llm import sovereignty_audit as SA

    cfg = cfg_mod.load(None, env={})
    aaa_log = tmp_path / "sec-aaa.jsonl"
    cfg["sovereignty_audit"]["store_file"] = str(aaa_log)
    lead = {"user": "owner-lead", "role": "lead"}
    viewer = {"user": "auditor-ro", "role": "viewer"}
    digest = hashlib.sha256(b"artifact").hexdigest()

    # Unauthenticated and viewer denied write; unauthenticated denied read/verify
    for unauth in (None, viewer, {"user": "rm", "role": "release-manager"}):
        with pytest.raises(PermissionError):
            SA.record_sovereignty_event(
                cfg,
                run_id="r-rbac",
                step="access",
                actor=unauth,
                content_sha256=digest,
                target="proj",
            )
    for bad_reader in (None, {"user": "v", "role": "viewer"}, {"user": "rm", "role": "release-manager"}):
        with pytest.raises(PermissionError):
            SA.query_run_audit_entries(cfg, run_id="r-rbac", actor=bad_reader)
        with pytest.raises(PermissionError):
            SA.verify_audit_store(cfg, actor=bad_reader)

    # Bounded pagination & zero directory scans on hot paths
    def forbid_scan(*args, **kwargs):
        raise AssertionError("hot path must not scan filesystem")

    monkeypatch.setattr(os, "walk", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "glob", forbid_scan)
    monkeypatch.setattr(pathlib.Path, "rglob", forbid_scan)

    for i in range(5):
        SA.record_sovereignty_event(
            cfg,
            run_id="r-page",
            step="access",
            actor=lead,
            content_sha256=hashlib.sha256(f"snap-{i}".encode()).hexdigest(),
            target=f"sess-{i}",
        )

    paged = SA.query_run_audit_entries(cfg, run_id="r-page", actor=lead, limit=3)
    assert len(paged["entries"]) == 3
    assert paged["truncated"] is True

    with pytest.raises(SA.SovereigntyAuditError, match="limit"):
        SA.query_run_audit_entries(cfg, run_id="r-page", actor=lead, limit=0)
    with pytest.raises(SA.SovereigntyAuditError, match="limit"):
        SA.query_run_audit_entries(cfg, run_id="r-page", actor=lead, limit=9999)

    # I/O budget breach fails closed
    cfg["sovereignty_audit"]["io_budget"]["max_writes"] = 0
    with pytest.raises(SA.SovereigntyAuditError, match="io_budget_exceeded"):
        SA.record_sovereignty_event(
            cfg,
            run_id="r-budget",
            step="teardown",
            actor=lead,
            content_sha256=digest,
            target="sess-budget",
        )
