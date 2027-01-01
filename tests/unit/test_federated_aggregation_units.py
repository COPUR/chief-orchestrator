"""Red-first TDD unit and journey tests for ORCH-44 ([DM-SOV 10/14]):
Federated aggregation prototype (simulation only).

Trace: ORCH-44 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-44
Gherkin: features/backlog/orch_44.feature
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import math
import pathlib
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
import yaml
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import auth, config as cfg_mod

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "orch_44.feature"
PROTOTYPE_DOC_PATH = ROOT / "docs" / "adoption" / "dm-sov-10-federated-aggregation-prototype.md"
TEST_SIGNING_KEY = b"dm-sov-10-simulation-manifest-key-32b!"


def test_orch_44_gherkin_feature_parses_with_traceability():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/orch_44.feature missing"
    doc = Parser().parse(FEATURE_PATH.read_text(encoding="utf-8"))
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@ORCH-44", "@UC-ORCH-BACKLOG", "@ORCH-FS-BACKLOG", "@ORCH-F-44"} <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    raw_text = FEATURE_PATH.read_text(encoding="utf-8")
    assert "is implemented as described" not in raw_text
    assert "handles that input" not in raw_text


def test_single_loader_federated_aggregation_defaults_env_and_fail_closed_validation(tmp_path):
    cfg = cfg_mod.load(None, env={})
    fa = cfg["federated_aggregation"]
    assert fa["enabled"] is True
    assert fa["simulation_only"] is True
    assert fa["synthetic_data_only"] is True
    assert fa["allowed_partitions"] == ["AE", "TR"]
    assert fa["min_partitions"] == 2
    assert fa["max_lora_rank"] == 32
    assert fa["max_tensor_elements"] == 65536
    assert fa["max_memory_bytes"] == 16 * 1024 * 1024
    assert fa["study_doc"].endswith("docs/adoption/dm-sov-10-federated-aggregation-prototype.md")
    assert fa["runs_dir"].endswith("var/decision-llm/federated-aggregation")
    assert fa["audit_log"].endswith("var/decision-llm/federated-aggregation-audit.jsonl")
    assert fa["io_budget"]["max_network_calls"] == 0

    custom_runs = tmp_path / "fed-runs"
    custom_audit = tmp_path / "fed-audit.jsonl"
    cfg_env = cfg_mod.load(
        None,
        env={
            "CHIEF_FED_AGG_RUNS_DIR": str(custom_runs),
            "CHIEF_FED_AGG_AUDIT_LOG": str(custom_audit),
            "CHIEF_FED_AGG_PARTITIONS": "AE,TR,DE",
        },
    )
    assert cfg_env["federated_aggregation"]["runs_dir"] == str(custom_runs)
    assert cfg_env["federated_aggregation"]["audit_log"] == str(custom_audit)
    assert cfg_env["federated_aggregation"]["allowed_partitions"] == ["AE", "TR", "DE"]

    invalid_patches = [
        ({"federated_aggregation": {"enabled": False}}, "federated_aggregation.enabled"),
        ({"federated_aggregation": {"simulation_only": False}}, "simulation_only"),
        ({"federated_aggregation": {"synthetic_data_only": False}}, "synthetic_data_only"),
        ({"federated_aggregation": {"allowed_partitions": ["AE"]}}, "allowed_partitions"),
        ({"federated_aggregation": {"allowed_partitions": ["AE", "AE"]}}, "allowed_partitions"),
        ({"federated_aggregation": {"min_partitions": 1}}, "min_partitions"),
        ({"federated_aggregation": {"max_lora_rank": 0}}, "max_lora_rank"),
        ({"federated_aggregation": {"max_lora_rank": 512}}, "max_lora_rank"),
        ({"federated_aggregation": {"max_tensor_elements": 0}}, "max_tensor_elements"),
        ({"federated_aggregation": {"max_memory_bytes": 1024}}, "max_memory_bytes"),
        ({"federated_aggregation": {"runs_dir": "  "}}, "runs_dir"),
        ({"federated_aggregation": {"audit_log": ""}}, "audit_log"),
        ({"federated_aggregation": {"study_doc": ""}}, "study_doc"),
        ({"federated_aggregation": {"io_budget": {"max_reads": 0}}}, "max_reads"),
        ({"federated_aggregation": {"io_budget": {"max_network_calls": 1}}}, "max_network_calls"),
    ]
    for patch, match in invalid_patches:
        bad = tmp_path / f"bad-{hashlib.sha1(json.dumps(patch, sort_keys=True).encode()).hexdigest()[:8]}.yaml"
        bad.write_text(yaml.safe_dump(patch), encoding="utf-8")
        with pytest.raises(cfg_mod.ConfigError, match=match):
            cfg_mod.load(path=bad, env={})


def test_two_country_partitions_fedavg_reproduces_combined_adapter_and_zero_raw_records_cross_boundary(tmp_path):
    from orchestrator.decision_llm import federated_aggregation as FA

    assert PROTOTYPE_DOC_PATH.is_file(), "Committed DM-SOV 10/14 prototype report missing"
    doc_md = PROTOTYPE_DOC_PATH.read_text(encoding="utf-8")
    for token in (
        "ORCH-44",
        "DM-SOV 10/14",
        "simulation_only",
        "synthetic_only",
        "FedAvg",
        "Partition Boundary",
        "HMAC-SHA256",
    ):
        assert token in doc_md

    cfg = cfg_mod.load(None, env={})
    fa_cfg = copy.deepcopy(cfg["federated_aggregation"])
    fa_cfg["runs_dir"] = str(tmp_path / "runs")
    fa_cfg["audit_log"] = str(tmp_path / "audit.jsonl")

    lead = {"user": "eng-lead", "role": "lead"}

    # Build isolated country partitions AE (60 synthetic records) and TR (40 synthetic records)
    # Each partition holds private sentinel strings that MUST NEVER cross the partition boundary.
    ae_sentinel = "SYNTH_PRIVATE_RECORD_AE_SENTINEL_9941"
    tr_sentinel = "SYNTH_PRIVATE_RECORD_TR_SENTINEL_7723"

    ae_workspace = tmp_path / "partition_ae"
    tr_workspace = tmp_path / "partition_tr"

    ae_records = FA.generate_synthetic_partition_records(
        country_partition="AE",
        count=60,
        seed=101,
        private_sentinel=ae_sentinel,
    )
    tr_records = FA.generate_synthetic_partition_records(
        country_partition="TR",
        count=40,
        seed=202,
        private_sentinel=tr_sentinel,
    )

    ae_export = FA.simulate_local_partition_lora_export(
        fa_cfg,
        partition_dir=ae_workspace,
        run_id="sim-fedavg-001",
        country_partition="AE",
        synthetic_records=ae_records,
        signing_key=TEST_SIGNING_KEY,
        actor=lead,
        lora_rank=4,
        in_features=6,
        out_features=4,
        lora_alpha=8.0,
    )
    tr_export = FA.simulate_local_partition_lora_export(
        fa_cfg,
        partition_dir=tr_workspace,
        run_id="sim-fedavg-001",
        country_partition="TR",
        synthetic_records=tr_records,
        signing_key=TEST_SIGNING_KEY,
        actor=lead,
        lora_rank=4,
        in_features=6,
        out_features=4,
        lora_alpha=8.0,
    )

    # Verify private vault keeps raw records inside partition_dir/private/, while outbound/ has ZERO raw records or sentinels!
    assert (ae_workspace / "private" / "synthetic_records.jsonl").is_file()
    assert ae_sentinel in (ae_workspace / "private" / "synthetic_records.jsonl").read_text(encoding="utf-8")
    for outbound_root in (ae_export["outbound_dir"], tr_export["outbound_dir"]):
        for p in pathlib.Path(outbound_root).rglob("*"):
            if p.is_file():
                txt = p.read_text(encoding="utf-8")
                assert ae_sentinel not in txt
                assert tr_sentinel not in txt
                assert "prompt" not in txt
                assert "completion" not in txt

    # Execute federated aggregation through the Temporal workflow (time-skipping test environment)
    async def _run_temporal():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            task_q = f"test-orch44-{uuid.uuid4().hex[:8]}"
            with ThreadPoolExecutor(max_workers=2) as pool:
                async with Worker(
                    env.client,
                    task_queue=task_q,
                    workflows=[FA.FederatedAggregationSimulationWorkflow],
                    activities=[FA.run_federated_aggregation_activity],
                    activity_executor=pool,
                ):
                    return await env.client.execute_workflow(
                        FA.FederatedAggregationSimulationWorkflow.run,
                        {
                            "fed_cfg": fa_cfg,
                            "run_id": "sim-fedavg-001",
                            "outbound_dirs": [ae_export["outbound_dir"], tr_export["outbound_dir"]],
                            "signing_key_hex": TEST_SIGNING_KEY.hex(),
                            "actor": lead,
                        },
                        id=f"wf-orch44-{uuid.uuid4().hex[:8]}",
                        task_queue=task_q,
                    )

    result = asyncio.run(_run_temporal())
    assert result["status"] == "aggregated"
    assert result["simulation_only"] is True
    assert result["idempotent_replay"] is False
    assert result["partitions"] == ["AE", "TR"]
    assert result["total_samples"] == 100
    assert result["weights_by_partition"] == {"AE": 0.6, "TR": 0.4}
    assert result["boundary_check"]["raw_records_crossed"] == 0

    # Verify exact FedAvg mathematical reproduction: W_combined = 0.6 * W_AE + 0.4 * W_TR
    ae_weights = json.loads(pathlib.Path(ae_export["weights_path"]).read_text(encoding="utf-8"))
    tr_weights = json.loads(pathlib.Path(tr_export["weights_path"]).read_text(encoding="utf-8"))
    combined_weights = json.loads(pathlib.Path(result["combined_weights_path"]).read_text(encoding="utf-8"))

    for mod_name in ("q_proj", "v_proj"):
        for mat_name in ("lora_a", "lora_b"):
            m_ae = ae_weights["modules"][mod_name][mat_name]
            m_tr = tr_weights["modules"][mod_name][mat_name]
            m_comb = combined_weights["modules"][mod_name][mat_name]
            for r_idx in range(len(m_comb)):
                for c_idx in range(len(m_comb[r_idx])):
                    expected = 0.6 * m_ae[r_idx][c_idx] + 0.4 * m_tr[r_idx][c_idx]
                    assert math.isclose(m_comb[r_idx][c_idx], expected, rel_tol=1e-9, abs_tol=1e-9)

    # Ensure zero raw sentinels exist anywhere under runs_dir or audit_log
    for root_scan in (pathlib.Path(fa_cfg["runs_dir"]), pathlib.Path(fa_cfg["audit_log"]).parent):
        for p in root_scan.rglob("*"):
            if p.is_file() and "partition_" not in str(p):
                content = p.read_text(encoding="utf-8")
                assert ae_sentinel not in content
                assert tr_sentinel not in content

    chain = FA.verify_audit_chain(fa_cfg, actor=lead)
    assert chain["valid"] is True
    assert chain["entries"] >= 1


def test_negative_raw_record_smuggling_unsigned_tampered_manifests_shape_mismatch_and_idempotency(tmp_path):
    from orchestrator.decision_llm import federated_aggregation as FA

    cfg = cfg_mod.load(None, env={})
    fa_cfg = copy.deepcopy(cfg["federated_aggregation"])
    fa_cfg["runs_dir"] = str(tmp_path / "runs")
    fa_cfg["audit_log"] = str(tmp_path / "audit.jsonl")
    lead = {"user": "eng-lead", "role": "lead"}

    ae_records = FA.generate_synthetic_partition_records(
        country_partition="AE", count=20, seed=11, private_sentinel="AE_SECRET_SENTINEL"
    )
    tr_records = FA.generate_synthetic_partition_records(
        country_partition="TR", count=20, seed=22, private_sentinel="TR_SECRET_SENTINEL"
    )
    ae_exp = FA.simulate_local_partition_lora_export(
        fa_cfg,
        partition_dir=tmp_path / "ae",
        run_id="sim-neg-01",
        country_partition="AE",
        synthetic_records=ae_records,
        signing_key=TEST_SIGNING_KEY,
        actor=lead,
    )
    tr_exp = FA.simulate_local_partition_lora_export(
        fa_cfg,
        partition_dir=tmp_path / "tr",
        run_id="sim-neg-01",
        country_partition="TR",
        synthetic_records=tr_records,
        signing_key=TEST_SIGNING_KEY,
        actor=lead,
    )

    # 1. Wrong signing key fails closed before aggregation
    with pytest.raises(FA.FederatedAggregationError) as exc_key:
        FA.aggregate_partition_bundles(
            fa_cfg,
            run_id="sim-neg-01",
            outbound_dirs=[ae_exp["outbound_dir"], tr_exp["outbound_dir"]],
            signing_key=b"wrong-signing-key-32-bytes-long!!",
            actor=lead,
            forbidden_sentinels=["AE_SECRET_SENTINEL", "TR_SECRET_SENTINEL"],
        )
    assert exc_key.value.reason_code == "invalid_manifest_signature"

    # 2. Smuggling raw records into outbound directory or weights JSON fails closed!
    smuggled_dir = tmp_path / "ae_smuggled"
    smuggled_dir.mkdir()
    for src_f in pathlib.Path(ae_exp["outbound_dir"]).iterdir():
        (smuggled_dir / src_f.name).write_text(src_f.read_text(encoding="utf-8"), encoding="utf-8")
    (smuggled_dir / "leaked_records.jsonl").write_text('{"prompt":"raw"}\n', encoding="utf-8")
    with pytest.raises(FA.FederatedAggregationError) as exc_extra_file:
        FA.aggregate_partition_bundles(
            fa_cfg,
            run_id="sim-neg-01",
            outbound_dirs=[str(smuggled_dir), tr_exp["outbound_dir"]],
            signing_key=TEST_SIGNING_KEY,
            actor=lead,
        )
    assert exc_extra_file.value.reason_code == "raw_records_crossed_boundary"

    # 3. Smuggling forbidden raw record key or sentinel inside signed weights JSON fails boundary check!
    smuggled_weights_dir = tmp_path / "ae_smuggled_json"
    smuggled_weights_dir.mkdir()
    w_obj = json.loads(pathlib.Path(ae_exp["weights_path"]).read_text(encoding="utf-8"))
    w_obj["raw_records"] = ["AE_SECRET_SENTINEL"]
    w_bytes = json.dumps(w_obj, sort_keys=True).encode("utf-8")
    (smuggled_weights_dir / "adapter_weights.json").write_bytes(w_bytes)
    m_obj = json.loads(pathlib.Path(ae_exp["manifest_path"]).read_text(encoding="utf-8"))
    m_obj["adapter_sha256"] = hashlib.sha256(w_bytes).hexdigest()
    signed_m = FA.sign_partition_manifest(m_obj, signing_key=TEST_SIGNING_KEY)
    (smuggled_weights_dir / "adapter_manifest.json").write_text(json.dumps(signed_m), encoding="utf-8")
    with pytest.raises(FA.FederatedAggregationError) as exc_raw_key:
        FA.aggregate_partition_bundles(
            fa_cfg,
            run_id="sim-neg-01",
            outbound_dirs=[str(smuggled_weights_dir), tr_exp["outbound_dir"]],
            signing_key=TEST_SIGNING_KEY,
            actor=lead,
            forbidden_sentinels=["AE_SECRET_SENTINEL"],
        )
    assert exc_raw_key.value.reason_code == "raw_records_crossed_boundary"

    # 4. Tampered adapter weights after manifest signing fails closed (`adapter_sha256_mismatch`)
    tampered_dir = tmp_path / "tr_tampered"
    tampered_dir.mkdir()
    for src_f in pathlib.Path(tr_exp["outbound_dir"]).iterdir():
        (tampered_dir / src_f.name).write_text(src_f.read_text(encoding="utf-8"), encoding="utf-8")
    tw = json.loads((tampered_dir / "adapter_weights.json").read_text(encoding="utf-8"))
    tw["modules"]["q_proj"]["lora_a"][0][0] += 0.5
    (tampered_dir / "adapter_weights.json").write_text(json.dumps(tw), encoding="utf-8")
    with pytest.raises(FA.FederatedAggregationError) as exc_sha:
        FA.aggregate_partition_bundles(
            fa_cfg,
            run_id="sim-neg-01",
            outbound_dirs=[ae_exp["outbound_dir"], str(tampered_dir)],
            signing_key=TEST_SIGNING_KEY,
            actor=lead,
        )
    assert exc_sha.value.reason_code == "adapter_sha256_mismatch"

    # 5. Non-synthetic records rejected at local export
    non_synth = copy.deepcopy(ae_records)
    non_synth[0]["data_origin"] = "production_raw"
    with pytest.raises(FA.FederatedAggregationError) as exc_nonsynth:
        FA.simulate_local_partition_lora_export(
            fa_cfg,
            partition_dir=tmp_path / "ae_bad_origin",
            run_id="sim-neg-01",
            country_partition="AE",
            synthetic_records=non_synth,
            signing_key=TEST_SIGNING_KEY,
            actor=lead,
        )
    assert exc_nonsynth.value.reason_code == "non_synthetic_data_forbidden"

    # 6. Duplicate partition or < 2 partitions or mismatched LoRA rank fails closed
    with pytest.raises(FA.FederatedAggregationError) as exc_dup:
        FA.aggregate_partition_bundles(
            fa_cfg,
            run_id="sim-neg-01",
            outbound_dirs=[ae_exp["outbound_dir"], ae_exp["outbound_dir"]],
            signing_key=TEST_SIGNING_KEY,
            actor=lead,
        )
    assert exc_dup.value.reason_code == "duplicate_country_partition"

    tr_diff_rank = FA.simulate_local_partition_lora_export(
        fa_cfg,
        partition_dir=tmp_path / "tr_rank8",
        run_id="sim-neg-01",
        country_partition="TR",
        synthetic_records=tr_records,
        signing_key=TEST_SIGNING_KEY,
        actor=lead,
        lora_rank=8,
    )
    with pytest.raises(FA.FederatedAggregationError) as exc_shape:
        FA.aggregate_partition_bundles(
            fa_cfg,
            run_id="sim-neg-01",
            outbound_dirs=[ae_exp["outbound_dir"], tr_diff_rank["outbound_dir"]],
            signing_key=TEST_SIGNING_KEY,
            actor=lead,
        )
    assert exc_shape.value.reason_code == "incompatible_adapter_spec"

    # Zero combined adapter written after all rejected runs!
    assert not (pathlib.Path(fa_cfg["runs_dir"]) / "sim-neg-01").exists()

    # 7. Idempotent replay on valid run
    first = FA.aggregate_partition_bundles(
        fa_cfg,
        run_id="sim-neg-01",
        outbound_dirs=[ae_exp["outbound_dir"], tr_exp["outbound_dir"]],
        signing_key=TEST_SIGNING_KEY,
        actor=lead,
    )
    audit_lines_before = pathlib.Path(fa_cfg["audit_log"]).read_text(encoding="utf-8").splitlines()
    second = FA.aggregate_partition_bundles(
        fa_cfg,
        run_id="sim-neg-01",
        outbound_dirs=[ae_exp["outbound_dir"], tr_exp["outbound_dir"]],
        signing_key=TEST_SIGNING_KEY,
        actor=lead,
    )
    audit_lines_after = pathlib.Path(fa_cfg["audit_log"]).read_text(encoding="utf-8").splitlines()
    assert first["idempotent_replay"] is False
    assert second["idempotent_replay"] is True
    assert first["combined_adapter_sha256"] == second["combined_adapter_sha256"]
    assert len(audit_lines_before) == len(audit_lines_after)


def test_rbac_safety_limits_io_budget_and_audit_tamper_detection(tmp_path):
    from orchestrator.decision_llm import federated_aggregation as FA

    assert auth.can("lead", "federated.aggregate.run") is True
    assert auth.can("orchestrator", "federated.aggregate.run") is True
    assert auth.can("trainer", "federated.aggregate.run") is True
    assert auth.can("viewer", "federated.aggregate.run") is False
    assert auth.can("release-manager", "federated.aggregate.run") is False

    cfg = cfg_mod.load(None, env={})
    fa_cfg = copy.deepcopy(cfg["federated_aggregation"])
    fa_cfg["runs_dir"] = str(tmp_path / "runs")
    fa_cfg["audit_log"] = str(tmp_path / "audit.jsonl")

    viewer = {"user": "ro-user", "role": "viewer"}
    lead = {"user": "eng-lead", "role": "lead"}

    with pytest.raises(PermissionError):
        FA.verify_audit_chain(fa_cfg, actor=viewer)
    with pytest.raises(PermissionError):
        FA.verify_audit_chain(fa_cfg, actor=None)

    # Weak signing key (< 16 bytes) rejected
    ae_records = FA.generate_synthetic_partition_records(country_partition="AE", count=10, seed=1)
    with pytest.raises(FA.FederatedAggregationError) as exc_weak:
        FA.simulate_local_partition_lora_export(
            fa_cfg,
            partition_dir=tmp_path / "ae_weak",
            run_id="sim-lim-01",
            country_partition="AE",
            synthetic_records=ae_records,
            signing_key=b"short-key",
            actor=lead,
        )
    assert exc_weak.value.reason_code == "weak_signing_key"

    # Safety limit breaches: rank > max_lora_rank, unapproved partition, unsafe run_id
    with pytest.raises(FA.FederatedAggregationError) as exc_rank:
        FA.simulate_local_partition_lora_export(
            fa_cfg,
            partition_dir=tmp_path / "ae_bigrank",
            run_id="sim-lim-01",
            country_partition="AE",
            synthetic_records=ae_records,
            signing_key=TEST_SIGNING_KEY,
            actor=lead,
            lora_rank=64,
        )
    assert exc_rank.value.reason_code == "safety_limit_exceeded"

    with pytest.raises(FA.FederatedAggregationError) as exc_part:
        FA.simulate_local_partition_lora_export(
            fa_cfg,
            partition_dir=tmp_path / "us_unapproved",
            run_id="sim-lim-01",
            country_partition="US",
            synthetic_records=ae_records,
            signing_key=TEST_SIGNING_KEY,
            actor=lead,
        )
    assert exc_part.value.reason_code == "unapproved_country_partition"

    with pytest.raises(FA.FederatedAggregationError) as exc_runid:
        FA.simulate_local_partition_lora_export(
            fa_cfg,
            partition_dir=tmp_path / "ae_badid",
            run_id="../escape",
            country_partition="AE",
            synthetic_records=ae_records,
            signing_key=TEST_SIGNING_KEY,
            actor=lead,
        )
    assert exc_runid.value.reason_code == "invalid_run_id"

    # Record a valid run, then verify I/O budget overrun and audit log tamper detection
    ae_exp = FA.simulate_local_partition_lora_export(
        fa_cfg,
        partition_dir=tmp_path / "ae_ok",
        run_id="sim-lim-01",
        country_partition="AE",
        synthetic_records=ae_records,
        signing_key=TEST_SIGNING_KEY,
        actor=lead,
    )
    tr_records = FA.generate_synthetic_partition_records(country_partition="TR", count=10, seed=2)
    tr_exp = FA.simulate_local_partition_lora_export(
        fa_cfg,
        partition_dir=tmp_path / "tr_ok",
        run_id="sim-lim-01",
        country_partition="TR",
        synthetic_records=tr_records,
        signing_key=TEST_SIGNING_KEY,
        actor=lead,
    )
    FA.aggregate_partition_bundles(
        fa_cfg,
        run_id="sim-lim-01",
        outbound_dirs=[ae_exp["outbound_dir"], tr_exp["outbound_dir"]],
        signing_key=TEST_SIGNING_KEY,
        actor=lead,
    )

    tiny_budget_cfg = copy.deepcopy(fa_cfg)
    tiny_budget_cfg["io_budget"]["max_reads"] = 0
    with pytest.raises(FA.FederatedAggregationError) as exc_io:
        FA.verify_audit_chain(tiny_budget_cfg, actor=lead)
    assert exc_io.value.reason_code == "io_budget_exceeded"

    # Tamper with audit log entry -> verify_audit_chain fails closed
    audit_p = pathlib.Path(fa_cfg["audit_log"])
    lines = audit_p.read_text(encoding="utf-8").splitlines()
    tampered_entry = json.loads(lines[0])
    tampered_entry["total_samples"] = 99999
    lines[0] = json.dumps(tampered_entry, sort_keys=True)
    audit_p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(FA.FederatedAggregationError) as exc_tamper:
        FA.verify_audit_chain(fa_cfg, actor=lead)
    assert exc_tamper.value.reason_code == "audit_chain_tampered"

    # Additional defensive fail-closed guard branches
    disabled_cfg = copy.deepcopy(fa_cfg)
    disabled_cfg["simulation_only"] = False
    with pytest.raises(FA.FederatedAggregationError) as exc_dis:
        FA.simulate_local_partition_lora_export(
            disabled_cfg,
            partition_dir=tmp_path / "dis",
            run_id="sim-dis",
            country_partition="AE",
            synthetic_records=ae_records,
            signing_key=TEST_SIGNING_KEY,
            actor=lead,
        )
    assert exc_dis.value.reason_code == "simulation_policy_disabled"

    with pytest.raises(FA.FederatedAggregationError):
        FA.generate_synthetic_partition_records(country_partition="", count=0)

    for bad_manifest, code in [
        ("not-a-dict", "invalid_manifest_shape"),
        ({"schema_version": "wrong"}, "invalid_manifest_schema"),
        ({"schema_version": FA.MANIFEST_SCHEMA_VERSION, "simulation_only": False}, "non_synthetic_data_forbidden"),
        (
            {
                "schema_version": FA.MANIFEST_SCHEMA_VERSION,
                "simulation_only": True,
                "data_origin": "synthetic_only",
                "raw_records_included": True,
            },
            "raw_records_crossed_boundary",
        ),
        (
            {
                "schema_version": FA.MANIFEST_SCHEMA_VERSION,
                "simulation_only": True,
                "data_origin": "synthetic_only",
                "raw_records_included": False,
                "country_partition": "US",
            },
            "unapproved_country_partition",
        ),
        (
            {
                "schema_version": FA.MANIFEST_SCHEMA_VERSION,
                "simulation_only": True,
                "data_origin": "synthetic_only",
                "raw_records_included": False,
                "country_partition": "AE",
                "signature": "bad",
            },
            "missing_manifest_signature",
        ),
    ]:
        with pytest.raises(FA.FederatedAggregationError) as exc_m:
            FA.verify_partition_manifest(
                bad_manifest,  # type: ignore[arg-type]
                weights_bytes=b"{}",
                signing_key=TEST_SIGNING_KEY,
                allowed_partitions=["AE", "TR"],
            )
        assert exc_m.value.reason_code == code

    # Cross-partition record, tensor memory cap, missing/incomplete outbound dir, and non-numeric matrix entry
    cross_rec = copy.deepcopy(ae_records)
    cross_rec[0]["country_partition"] = "TR"
    with pytest.raises(FA.FederatedAggregationError) as exc_cross:
        FA.simulate_local_partition_lora_export(
            fa_cfg,
            partition_dir=tmp_path / "cross",
            run_id="sim-cross",
            country_partition="AE",
            synthetic_records=cross_rec,
            signing_key=TEST_SIGNING_KEY,
            actor=lead,
        )
    assert exc_cross.value.reason_code == "cross_partition_record_rejected"

    with pytest.raises(FA.FederatedAggregationError) as exc_elems:
        FA.simulate_local_partition_lora_export(
            fa_cfg,
            partition_dir=tmp_path / "huge",
            run_id="sim-huge",
            country_partition="AE",
            synthetic_records=ae_records,
            signing_key=TEST_SIGNING_KEY,
            actor=lead,
            lora_rank=16,
            in_features=4096,
            out_features=4096,
        )
    assert exc_elems.value.reason_code == "safety_limit_exceeded"

    with pytest.raises(FA.FederatedAggregationError) as exc_insuff:
        FA.aggregate_partition_bundles(
            fa_cfg,
            run_id="sim-insuff",
            outbound_dirs=[ae_exp["outbound_dir"]],
            signing_key=TEST_SIGNING_KEY,
            actor=lead,
        )
    assert exc_insuff.value.reason_code == "insufficient_partitions"

    with pytest.raises(FA.FederatedAggregationError) as exc_miss:
        FA.aggregate_partition_bundles(
            fa_cfg,
            run_id="sim-miss",
            outbound_dirs=[str(tmp_path / "nonexistent"), tr_exp["outbound_dir"]],
            signing_key=TEST_SIGNING_KEY,
            actor=lead,
        )
    assert exc_miss.value.reason_code == "missing_outbound_dir"

    incomp_dir = tmp_path / "incomp"
    incomp_dir.mkdir()
    (incomp_dir / "adapter_weights.json").write_text("{}", encoding="utf-8")
    with pytest.raises(FA.FederatedAggregationError) as exc_inc:
        FA.aggregate_partition_bundles(
            fa_cfg,
            run_id="sim-inc",
            outbound_dirs=[str(incomp_dir), tr_exp["outbound_dir"]],
            signing_key=TEST_SIGNING_KEY,
            actor=lead,
        )
    assert exc_inc.value.reason_code == "incomplete_outbound_bundle"

    with pytest.raises(FA.FederatedAggregationError) as exc_nan:
        FA._validate_matrix_2d([["nan_str"]], rows=1, cols=1, label="bad")
    assert exc_nan.value.reason_code == "raw_records_crossed_boundary"

