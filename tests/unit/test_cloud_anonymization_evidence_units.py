"""Red-first TDD unit and journey tests for ORCH-42 ([DM-SOV 8/14]):
Evidence pack for the cloud anonymization run and article-claim gate.

Trace: ORCH-42 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-42
Gherkin: features/backlog/orch_42.feature
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import pathlib
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
import yaml
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import auth, config as cfg_mod

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "orch_42.feature"
EVIDENCE_DOC_PATH = ROOT / "docs" / "adoption" / "dm-sov-08-cloud-anonymization-evidence-pack.md"

REQUIRED_SIX_CONTROLS = (
    "secret_file_exclusion",
    "exact_uploaded_file_list",
    "transport_security",
    "runtime_teardown",
    "no_data_left_behind",
    "owner_only_access",
)


def test_orch_42_gherkin_feature_parses_with_traceability():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/orch_42.feature missing"
    doc = Parser().parse(FEATURE_PATH.read_text(encoding="utf-8"))
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@ORCH-42", "@UC-ORCH-BACKLOG", "@ORCH-FS-BACKLOG", "@ORCH-F-42"} <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4


def test_single_loader_cloud_evidence_defaults_env_and_fail_closed_validation(tmp_path):
    cfg = cfg_mod.load(None, env={})
    cae = cfg["cloud_anonymization_evidence"]
    assert cae["enabled"] is True
    assert tuple(cae["required_controls"]) == REQUIRED_SIX_CONTROLS
    assert cae["allow_unproven_article_claims"] is False
    assert cae["evidence_doc"].endswith("docs/adoption/dm-sov-08-cloud-anonymization-evidence-pack.md")
    assert cae["packs_dir"].endswith("var/decision-llm/cloud-evidence-packs")
    assert cae["audit_log"].endswith("var/decision-llm/cloud-evidence-audit.jsonl")
    assert cae["io_budget"]["max_network_calls"] == 0

    custom_dir = tmp_path / "packs"
    custom_audit = tmp_path / "cloud-ev-audit.jsonl"
    cfg_env = cfg_mod.load(
        None,
        env={
            "CHIEF_CLOUD_EVIDENCE_PACKS_DIR": str(custom_dir),
            "CHIEF_CLOUD_EVIDENCE_AUDIT_LOG": str(custom_audit),
        },
    )
    assert cfg_env["cloud_anonymization_evidence"]["packs_dir"] == str(custom_dir)
    assert cfg_env["cloud_anonymization_evidence"]["audit_log"] == str(custom_audit)

    invalid_patches = [
        ({"cloud_anonymization_evidence": {"enabled": False}}, "cloud_anonymization_evidence.enabled"),
        ({"cloud_anonymization_evidence": {"allow_unproven_article_claims": True}}, "allow_unproven_article_claims"),
        ({"cloud_anonymization_evidence": {"required_controls": ["secret_file_exclusion"]}}, "required_controls"),
        ({"cloud_anonymization_evidence": {"packs_dir": "   "}}, "packs_dir"),
        ({"cloud_anonymization_evidence": {"audit_log": ""}}, "audit_log"),
        ({"cloud_anonymization_evidence": {"evidence_doc": ""}}, "evidence_doc"),
        ({"cloud_anonymization_evidence": {"io_budget": {"max_reads": 0}}}, "max_reads"),
        ({"cloud_anonymization_evidence": {"io_budget": {"max_network_calls": 1}}}, "max_network_calls"),
    ]
    for patch, match in invalid_patches:
        bad = tmp_path / f"bad-{hashlib.sha1(json.dumps(patch, sort_keys=True).encode()).hexdigest()[:8]}.yaml"
        bad.write_text(yaml.safe_dump(patch), encoding="utf-8")
        with pytest.raises(cfg_mod.ConfigError, match=match):
            cfg_mod.load(path=bad, env={})


def test_historical_el86_and_hardened_runs_temporal_journey_and_article_gate(tmp_path):
    from orchestrator.decision_llm import cloud_anonymization_evidence as CAE

    assert EVIDENCE_DOC_PATH.is_file(), "Committed DM-SOV 8/14 evidence pack markdown missing"
    doc_md = EVIDENCE_DOC_PATH.read_text(encoding="utf-8")
    for required_token in (
        "ORCH-42",
        "EL-86",
        "secret_file_exclusion",
        "exact_uploaded_file_list",
        "transport_security",
        "runtime_teardown",
        "no_data_left_behind",
        "owner_only_access",
        "evidenced",
        "not_evidenced",
        "Article Update Rules",
    ):
        assert required_token in doc_md

    cfg = cfg_mod.load(None, env={})
    cae_cfg = copy.deepcopy(cfg["cloud_anonymization_evidence"])
    cae_cfg["packs_dir"] = str(tmp_path / "packs")
    cae_cfg["audit_log"] = str(tmp_path / "audit.jsonl")

    lead = {"user": "eng-lead", "role": "lead"}
    baselines = CAE.repo_verified_run_evidence_baselines()
    assert {"el86_run3_cloud_masking_as_ran", "el122_run5_and_nightly_l4_hardened"} <= set(baselines)

    # 1) Historical EL-86 run3 (when anonymization/masking ran inside the rented Colab CPU runtime):
    #    secret_file_exclusion + transport_security are evidenced;
    #    exact_uploaded_file_list, runtime_teardown, no_data_left_behind, and owner_only_access are not_evidenced!
    el86_pack = CAE.evaluate_and_record_evidence_pack(
        cae_cfg,
        pack_id="dm-sov-08-el86-run3",
        run_label="EL-86 run3 cloud-side masking run",
        controls=baselines["el86_run3_cloud_masking_as_ran"],
        actor=lead,
    )
    assert set(el86_pack["controls"]) == set(REQUIRED_SIX_CONTROLS)
    assert el86_pack["controls"]["secret_file_exclusion"]["status"] == "evidenced"
    assert el86_pack["controls"]["transport_security"]["status"] == "evidenced"
    assert el86_pack["controls"]["exact_uploaded_file_list"]["status"] == "not_evidenced"
    assert el86_pack["controls"]["runtime_teardown"]["status"] == "not_evidenced"
    assert el86_pack["controls"]["no_data_left_behind"]["status"] == "not_evidenced"
    assert el86_pack["controls"]["owner_only_access"]["status"] == "not_evidenced"
    assert el86_pack["summary"]["evidenced_count"] == 2
    assert el86_pack["summary"]["not_evidenced_count"] == 4

    # Article update eligibility MUST only allow the 2 evidenced controls for EL-86
    for cid, entry in el86_pack["controls"].items():
        assert entry["article_update_allowed"] is (entry["status"] == "evidenced"), cid

    # Validating article claims against EL-86 pack passes when only evidenced controls are claimed as active
    gate_ok = CAE.gate_article_claims(
        el86_pack,
        proposed_claims=[
            {"control_id": "secret_file_exclusion", "claim_state": "active_in_run"},
            {"control_id": "transport_security", "claim_state": "active_in_run"},
            {"control_id": "runtime_teardown", "claim_state": "roadmap_or_not_evidenced"},
            {"control_id": "no_data_left_behind", "claim_state": "roadmap_or_not_evidenced"},
            {"control_id": "owner_only_access", "claim_state": "roadmap_or_not_evidenced"},
        ],
    )
    assert gate_ok["allowed"] is True
    assert set(gate_ok["evidenced_active_claims"]) == {"secret_file_exclusion", "transport_security"}

    # 2) Post-hardening EL-122 run5 / PLT-165 nightly L4 run via Temporal workflow:
    #    secret_file_exclusion, exact_uploaded_file_list, transport_security, runtime_teardown are evidenced;
    #    no_data_left_behind (remote provider post-stop wipe proof) & owner_only_access (remote IAM/MFA log) remain not_evidenced in historical run logs!
    async def _run_temporal():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            task_q = f"test-orch42-{uuid.uuid4().hex[:8]}"
            with ThreadPoolExecutor(max_workers=2) as pool:
                async with Worker(
                    env.client,
                    task_queue=task_q,
                    workflows=[CAE.CloudAnonymizationEvidenceWorkflow],
                    activities=[CAE.record_cloud_anonymization_evidence_activity],
                    activity_executor=pool,
                ):
                    return await env.client.execute_workflow(
                        CAE.CloudAnonymizationEvidenceWorkflow.run,
                        {
                            "evidence_cfg": cae_cfg,
                            "pack_id": "dm-sov-08-el122-run5-nightly",
                            "run_label": "EL-122 run5 and PLT-165 nightly L4 run records",
                            "controls": baselines["el122_run5_and_nightly_l4_hardened"],
                            "actor": lead,
                        },
                        id=f"wf-orch42-{uuid.uuid4().hex[:8]}",
                        task_queue=task_q,
                    )

    run5_pack = asyncio.run(_run_temporal())
    assert run5_pack["controls"]["secret_file_exclusion"]["status"] == "evidenced"
    assert run5_pack["controls"]["exact_uploaded_file_list"]["status"] == "evidenced"
    assert run5_pack["controls"]["transport_security"]["status"] == "evidenced"
    assert run5_pack["controls"]["runtime_teardown"]["status"] == "evidenced"
    assert run5_pack["controls"]["no_data_left_behind"]["status"] == "not_evidenced"
    assert run5_pack["controls"]["owner_only_access"]["status"] == "not_evidenced"
    assert run5_pack["summary"]["evidenced_count"] == 4
    assert run5_pack["summary"]["not_evidenced_count"] == 2

    chain_res = CAE.verify_audit_chain(cae_cfg, actor=lead)
    assert chain_res["valid"] is True
    assert chain_res["entries"] == 2


def test_negative_missing_controls_fabricated_evidence_unproven_article_claims_and_idempotency(tmp_path):
    from orchestrator.decision_llm import cloud_anonymization_evidence as CAE

    cfg = cfg_mod.load(None, env={})
    cae_cfg = copy.deepcopy(cfg["cloud_anonymization_evidence"])
    cae_cfg["packs_dir"] = str(tmp_path / "packs")
    cae_cfg["audit_log"] = str(tmp_path / "audit.jsonl")
    lead = {"user": "eng-lead", "role": "lead"}

    base_controls = copy.deepcopy(CAE.repo_verified_run_evidence_baselines()["el86_run3_cloud_masking_as_ran"])

    # 1) Missing any of the 6 required controls fails closed
    incomplete = copy.deepcopy(base_controls)
    incomplete.pop("owner_only_access")
    with pytest.raises(CAE.CloudAnonymizationEvidenceError) as exc_missing:
        CAE.evaluate_and_record_evidence_pack(
            cae_cfg,
            pack_id="dm-sov-08-missing",
            run_label="incomplete",
            controls=incomplete,
            actor=lead,
        )
    assert exc_missing.value.reason_code == "missing_required_controls"
    assert not (tmp_path / "packs" / "dm-sov-08-missing.json").exists()

    # 2) Unknown extra control fails closed
    extra = copy.deepcopy(base_controls)
    extra["invented_control"] = copy.deepcopy(base_controls["secret_file_exclusion"])
    with pytest.raises(CAE.CloudAnonymizationEvidenceError) as exc_unknown:
        CAE.evaluate_and_record_evidence_pack(
            cae_cfg,
            pack_id="dm-sov-08-unknown",
            run_label="extra",
            controls=extra,
            actor=lead,
        )
    assert exc_unknown.value.reason_code == "unknown_controls"

    # 3) Marking a control "evidenced" without proof artifacts / citations fails closed (zero fabrication)
    fabricated = copy.deepcopy(base_controls)
    fabricated["no_data_left_behind"]["status"] = "evidenced"
    fabricated["no_data_left_behind"]["artifacts"] = []
    with pytest.raises(CAE.CloudAnonymizationEvidenceError) as exc_fab:
        CAE.evaluate_and_record_evidence_pack(
            cae_cfg,
            pack_id="dm-sov-08-fabricated",
            run_label="fabricated",
            controls=fabricated,
            actor=lead,
        )
    assert exc_fab.value.reason_code == "missing_evidence_artifacts"

    # 4) Invalid SHA-256 digest on an artifact fails closed
    bad_sha = copy.deepcopy(base_controls)
    bad_sha["secret_file_exclusion"]["artifacts"][0]["sha256"] = "not-a-valid-sha256"
    with pytest.raises(CAE.CloudAnonymizationEvidenceError) as exc_sha:
        CAE.evaluate_and_record_evidence_pack(
            cae_cfg,
            pack_id="dm-sov-08-badsha",
            run_label="bad sha",
            controls=bad_sha,
            actor=lead,
        )
    assert exc_sha.value.reason_code == "invalid_artifact_sha256"

    # 5) Invalid status enum or unsafe pack_id fails closed
    bad_status = copy.deepcopy(base_controls)
    bad_status["runtime_teardown"]["status"] = "partially_maybe"
    with pytest.raises(CAE.CloudAnonymizationEvidenceError) as exc_st:
        CAE.evaluate_and_record_evidence_pack(
            cae_cfg,
            pack_id="dm-sov-08-badst",
            run_label="bad status",
            controls=bad_status,
            actor=lead,
        )
    assert exc_st.value.reason_code == "invalid_control_status"

    with pytest.raises(CAE.CloudAnonymizationEvidenceError) as exc_pid:
        CAE.evaluate_and_record_evidence_pack(
            cae_cfg,
            pack_id="../escape",
            run_label="escape",
            controls=base_controls,
            actor=lead,
        )
    assert exc_pid.value.reason_code == "invalid_pack_id"

    # 6) Article claim gate rejects claiming a not_evidenced control as active_in_run
    recorded = CAE.evaluate_and_record_evidence_pack(
        cae_cfg,
        pack_id="dm-sov-08-idem",
        run_label="EL-86 run3 baseline",
        controls=base_controls,
        actor=lead,
    )
    assert recorded["idempotent_replay"] is False

    with pytest.raises(CAE.CloudAnonymizationEvidenceError) as exc_claim:
        CAE.gate_article_claims(
            recorded,
            proposed_claims=[
                {"control_id": "no_data_left_behind", "claim_state": "active_in_run"},
            ],
        )
    assert exc_claim.value.reason_code == "unproven_article_claim"

    # 7) Idempotency: re-running with identical inputs returns idempotent_replay=True and appends nothing
    replay = CAE.evaluate_and_record_evidence_pack(
        cae_cfg,
        pack_id="dm-sov-08-idem",
        run_label="EL-86 run3 baseline",
        controls=base_controls,
        actor=lead,
    )
    assert replay["idempotent_replay"] is True
    assert replay["pack_sha256"] == recorded["pack_sha256"]
    assert CAE.verify_audit_chain(cae_cfg, actor=lead)["entries"] == 1

    # Conflicting inputs on existing pack_id fail closed without overwriting
    mutated = copy.deepcopy(base_controls)
    mutated["runtime_teardown"]["finding_summary"] = "Different summary text causing hash conflict"
    with pytest.raises(CAE.CloudAnonymizationEvidenceError) as exc_conf:
        CAE.evaluate_and_record_evidence_pack(
            cae_cfg,
            pack_id="dm-sov-08-idem",
            run_label="EL-86 run3 baseline",
            controls=mutated,
            actor=lead,
        )
    assert exc_conf.value.reason_code == "pack_id_conflict"


def test_rbac_io_budget_audit_tamper_and_edge_branches(tmp_path):
    from orchestrator.decision_llm import cloud_anonymization_evidence as CAE

    assert auth.can("lead", "cloud.evidence.record")
    assert auth.can("orchestrator", "cloud.evidence.record")
    assert auth.can("lead", "cloud.evidence.read")
    assert auth.can("orchestrator", "cloud.evidence.read")
    assert auth.can("trainer", "cloud.evidence.read")
    assert not auth.can("trainer", "cloud.evidence.record")
    assert not auth.can("viewer", "cloud.evidence.read")

    cfg = cfg_mod.load(None, env={})
    cae_cfg = copy.deepcopy(cfg["cloud_anonymization_evidence"])
    cae_cfg["packs_dir"] = str(tmp_path / "packs")
    cae_cfg["audit_log"] = str(tmp_path / "audit.jsonl")

    viewer = {"user": "ro-viewer", "role": "viewer"}
    trainer = {"user": "ml-trainer", "role": "trainer"}
    lead = {"user": "eng-lead", "role": "lead"}
    base_controls = CAE.repo_verified_run_evidence_baselines()["el86_run3_cloud_masking_as_ran"]

    with pytest.raises(PermissionError):
        CAE.evaluate_and_record_evidence_pack(
            cae_cfg,
            pack_id="dm-sov-08-unauth",
            run_label="unauth",
            controls=base_controls,
            actor=viewer,
        )
    with pytest.raises(PermissionError):
        CAE.evaluate_and_record_evidence_pack(
            cae_cfg,
            pack_id="dm-sov-08-unauth2",
            run_label="unauth2",
            controls=base_controls,
            actor=trainer,
        )
    with pytest.raises(PermissionError):
        CAE.verify_audit_chain(cae_cfg, actor=viewer)

    # I/O budget overrun fails closed before writing partial files
    tight_cfg = copy.deepcopy(cae_cfg)
    tight_cfg["io_budget"] = {"max_reads": 1, "max_writes": 0, "max_network_calls": 0, "max_latency_ms": 500}
    with pytest.raises(CAE.CloudAnonymizationEvidenceError) as exc_budget:
        CAE.evaluate_and_record_evidence_pack(
            tight_cfg,
            pack_id="dm-sov-08-tight",
            run_label="tight budget",
            controls=base_controls,
            actor=lead,
        )
    assert exc_budget.value.reason_code == "io_budget_exceeded"
    assert not (tmp_path / "packs" / "dm-sov-08-tight.json").exists()

    # Record a valid pack, verify trainer can read/verify chain, then test tamper detection and edge validations
    pack = CAE.evaluate_and_record_evidence_pack(
        cae_cfg,
        pack_id="dm-sov-08-chain",
        run_label="chain test",
        controls=base_controls,
        actor=lead,
    )
    assert CAE.verify_audit_chain(cae_cfg, actor=trainer)["entries"] == 1
    loaded = CAE.read_evidence_pack(cae_cfg, pack_id="dm-sov-08-chain", actor=trainer)
    assert loaded["pack_sha256"] == pack["pack_sha256"]

    with pytest.raises(CAE.CloudAnonymizationEvidenceError) as exc_notfound:
        CAE.read_evidence_pack(cae_cfg, pack_id="dm-sov-08-does-not-exist", actor=trainer)
    assert exc_notfound.value.reason_code == "pack_not_found"

    with pytest.raises(CAE.CloudAnonymizationEvidenceError) as exc_lbl:
        CAE.evaluate_and_record_evidence_pack(
            cae_cfg,
            pack_id="dm-sov-08-nolbl",
            run_label="   ",
            controls=base_controls,
            actor=lead,
        )
    assert exc_lbl.value.reason_code == "invalid_run_label"

    with pytest.raises(CAE.CloudAnonymizationEvidenceError) as exc_badclaim:
        CAE.gate_article_claims(pack, proposed_claims=[{"control_id": "unknown_ctrl", "claim_state": "active_in_run"}])
    assert exc_badclaim.value.reason_code == "unknown_control_claim"

    with pytest.raises(CAE.CloudAnonymizationEvidenceError) as exc_badstate:
        CAE.gate_article_claims(pack, proposed_claims=[{"control_id": "secret_file_exclusion", "claim_state": "bad_state"}])
    assert exc_badstate.value.reason_code == "invalid_claim_state"

    audit_path = pathlib.Path(cae_cfg["audit_log"])
    audit_path.write_text(audit_path.read_text(encoding="utf-8").replace("dm-sov-08-chain", "tampered-pack"), encoding="utf-8")
    with pytest.raises(CAE.CloudAnonymizationEvidenceError) as exc_tamper:
        CAE.verify_audit_chain(cae_cfg, actor=lead)
    assert exc_tamper.value.reason_code == "audit_chain_tampered"
