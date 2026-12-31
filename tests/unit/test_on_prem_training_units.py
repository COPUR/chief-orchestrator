"""Red-first TDD unit and journey tests for ORCH-41 ([DM-SOV 7/14]):
On-premise training sizing, cost study, go/no-go proposal, and owner-only installation gate.

Trace: ORCH-41 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-41
Gherkin: features/backlog/orch_41.feature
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
FEATURE_PATH = ROOT / "features" / "backlog" / "orch_41.feature"
STUDY_DOC_PATH = ROOT / "docs" / "adoption" / "dm-sov-07-on-premise-training-study.md"


def test_orch_41_gherkin_feature_parses_with_traceability():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/orch_41.feature missing"
    doc = Parser().parse(FEATURE_PATH.read_text(encoding="utf-8"))
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@ORCH-41", "@UC-ORCH-BACKLOG", "@ORCH-FS-BACKLOG", "@ORCH-F-41"} <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4


def test_single_loader_on_prem_training_defaults_env_and_fail_closed_validation(tmp_path):
    cfg = cfg_mod.load(None, env={})
    opt = cfg["on_prem_training"]
    assert opt["enabled"] is True
    assert opt["allow_install"] is False
    assert opt["owner_approval_status"] == "pending_owner_decision"
    assert opt["max_payback_months"] == 18.0
    assert opt["min_vram_headroom_gib"] == 2.0
    assert opt["study_doc"].endswith("docs/adoption/dm-sov-07-on-premise-training-study.md")
    assert opt["proposals_dir"].endswith("var/decision-llm/on-prem-proposals")
    assert opt["audit_log"].endswith("var/decision-llm/on-prem-training-audit.jsonl")
    assert opt["io_budget"]["max_network_calls"] == 0

    custom_dir = tmp_path / "proposals"
    custom_audit = tmp_path / "onprem-audit.jsonl"
    cfg_env = cfg_mod.load(
        None,
        env={
            "CHIEF_ONPREM_TRAINING_PROPOSALS_DIR": str(custom_dir),
            "CHIEF_ONPREM_TRAINING_AUDIT_LOG": str(custom_audit),
            "CHIEF_ONPREM_TRAINING_MAX_PAYBACK_MONTHS": "24.0",
        },
    )
    assert cfg_env["on_prem_training"]["proposals_dir"] == str(custom_dir)
    assert cfg_env["on_prem_training"]["audit_log"] == str(custom_audit)
    assert cfg_env["on_prem_training"]["max_payback_months"] == 24.0

    with pytest.raises(cfg_mod.ConfigError, match="CHIEF_ONPREM_TRAINING_MAX_PAYBACK_MONTHS"):
        cfg_mod.load(None, env={"CHIEF_ONPREM_TRAINING_MAX_PAYBACK_MONTHS": "not-a-float"})

    with pytest.raises(cfg_mod.ConfigError, match="CHIEF_ONPREM_TRAINING_ALLOW_INSTALL"):
        cfg_mod.load(None, env={"CHIEF_ONPREM_TRAINING_ALLOW_INSTALL": "maybe"})

    # Enabling allow_install without owner_approval_status == approved_by_owner must fail closed
    with pytest.raises(cfg_mod.ConfigError, match="approved_by_owner"):
        cfg_mod.load(None, env={"CHIEF_ONPREM_TRAINING_ALLOW_INSTALL": "true"})

    invalid_patches = [
        ({"on_prem_training": {"enabled": False}}, "on_prem_training.enabled"),
        ({"on_prem_training": {"allow_install": True}}, "approved_by_owner"),
        ({"on_prem_training": {"owner_approval_status": "self_approved"}}, "owner_approval_status"),
        ({"on_prem_training": {"max_payback_months": 0}}, "max_payback_months"),
        ({"on_prem_training": {"min_vram_headroom_gib": 0.1}}, "min_vram_headroom_gib"),
        ({"on_prem_training": {"proposals_dir": "  "}}, "proposals_dir"),
        ({"on_prem_training": {"io_budget": {"max_reads": 0}}}, "max_reads"),
        ({"on_prem_training": {"io_budget": {"max_network_calls": 1}}}, "max_network_calls"),
    ]
    for patch, match in invalid_patches:
        bad = tmp_path / f"bad-{hashlib.sha1(json.dumps(patch, sort_keys=True).encode()).hexdigest()[:8]}.yaml"
        bad.write_text(yaml.safe_dump(patch), encoding="utf-8")
        with pytest.raises(cfg_mod.ConfigError, match=match):
            cfg_mod.load(path=bad, env={})


def test_measured_formulas_temporal_journey_and_committed_study_doc(tmp_path):
    from orchestrator.decision_llm import on_prem_training as OPT

    assert STUDY_DOC_PATH.is_file(), "Committed sizing & cost study doc missing"
    study_md = STUDY_DOC_PATH.read_text(encoding="utf-8")
    for required_section in (
        "ORCH-41",
        "VRAM",
        "TCO",
        "Break-Even",
        "Qwen/Qwen3.5-9B",
        "GO / NO-GO",
        "No Install Without Owner Approval",
    ):
        assert required_section in study_md

    cfg = cfg_mod.load(None, env={})
    opt_cfg = copy.deepcopy(cfg["on_prem_training"])
    opt_cfg["proposals_dir"] = str(tmp_path / "proposals")
    opt_cfg["audit_log"] = str(tmp_path / "audit.jsonl")

    lead = {"user": "eng-lead", "role": "lead"}
    candidates = OPT.repo_measured_baseline_candidates()
    assert set(candidates) == {"linux_vm_cpu_current", "dedicated_48gib_gpu_purchase", "existing_unified_32gib_slot"}

    # 1) Current CPU-only Linux VM fails VRAM fit -> NO_GO_VRAM_INSUFFICIENT
    res_vm = OPT.evaluate_and_record_proposal(
        opt_cfg,
        study_id="dm-sov-07-linux-vm",
        candidate_name="linux_vm_cpu_current",
        workload=candidates["linux_vm_cpu_current"]["workload"],
        cost_inputs=candidates["linux_vm_cpu_current"]["cost_inputs"],
        actor=lead,
    )
    assert res_vm["verdict"] == "NO_GO_VRAM_INSUFFICIENT"
    assert res_vm["vram"]["fits_vram"] is False
    assert res_vm["install_authorized"] is False
    assert res_vm["zero_external_egress"] is True

    # 2) Dedicated 48 GiB GPU workstation purchase fits bf16 VRAM, break-even > 18m at 1 run/day -> NO_GO_DEFER
    res_ws = OPT.evaluate_and_record_proposal(
        opt_cfg,
        study_id="dm-sov-07-workstation-48g",
        candidate_name="dedicated_48gib_gpu_purchase",
        workload=candidates["dedicated_48gib_gpu_purchase"]["workload"],
        cost_inputs=candidates["dedicated_48gib_gpu_purchase"]["cost_inputs"],
        actor=lead,
    )
    assert res_ws["vram"]["fits_vram"] is True
    assert res_ws["vram"]["required_vram_gib"] > 20.0
    assert res_ws["tco"]["breakeven_months"] is not None and res_ws["tco"]["breakeven_months"] > 18.0
    assert res_ws["verdict"] == "NO_GO_DEFER"
    assert res_ws["install_authorized"] is False

    # 3) Temporal workflow journey for zero-CapEx existing unified-memory off-hours slot -> GO_PENDING_OWNER_APPROVAL
    async def _run_temporal():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            task_q = f"test-orch41-{uuid.uuid4().hex[:8]}"
            with ThreadPoolExecutor(max_workers=2) as pool:
                async with Worker(
                    env.client,
                    task_queue=task_q,
                    workflows=[OPT.OnPremTrainingStudyWorkflow],
                    activities=[OPT.evaluate_on_prem_training_activity],
                    activity_executor=pool,
                ):
                    return await env.client.execute_workflow(
                        OPT.OnPremTrainingStudyWorkflow.run,
                        {
                            "on_prem_cfg": opt_cfg,
                            "study_id": "dm-sov-07-unified-slot",
                            "candidate_name": "existing_unified_32gib_slot",
                            "workload": candidates["existing_unified_32gib_slot"]["workload"],
                            "cost_inputs": candidates["existing_unified_32gib_slot"]["cost_inputs"],
                            "actor": lead,
                        },
                        id=f"wf-orch41-{uuid.uuid4().hex[:8]}",
                        task_queue=task_q,
                    )

    res_slot = asyncio.run(_run_temporal())
    assert res_slot["verdict"] == "GO_PENDING_OWNER_APPROVAL"
    assert res_slot["vram"]["fits_vram"] is True
    assert res_slot["tco"]["breakeven_months"] == 0.0
    assert res_slot["install_authorized"] is False
    assert res_slot["next_gate"] == "owner_approval_required_no_install"

    audit_check = OPT.verify_audit_chain(opt_cfg, actor=lead)
    assert audit_check["valid"] is True
    assert audit_check["entries"] == 3


def test_negative_unmeasured_figures_idempotency_and_study_conflict_fail_closed(tmp_path):
    from orchestrator.decision_llm import on_prem_training as OPT

    cfg = cfg_mod.load(None, env={})
    opt_cfg = copy.deepcopy(cfg["on_prem_training"])
    opt_cfg["proposals_dir"] = str(tmp_path / "proposals")
    opt_cfg["audit_log"] = str(tmp_path / "audit.jsonl")
    lead = {"user": "eng-lead", "role": "lead"}

    base = OPT.repo_measured_baseline_candidates()["existing_unified_32gib_slot"]

    # Estimated / unmeasured figure must fail closed with zero files written
    bad_workload = copy.deepcopy(base["workload"])
    bad_workload["base_params_b"]["source_type"] = "estimated"
    with pytest.raises(OPT.OnPremTrainingError) as exc_unmeasured:
        OPT.evaluate_and_record_proposal(
            opt_cfg,
            study_id="dm-sov-07-bad-est",
            candidate_name="bad",
            workload=bad_workload,
            cost_inputs=base["cost_inputs"],
            actor=lead,
        )
    assert exc_unmeasured.value.reason_code == "unmeasured_figure"
    assert not (tmp_path / "proposals" / "dm-sov-07-bad-est.json").exists()

    # Missing provenance string must fail closed
    no_prov = copy.deepcopy(base["cost_inputs"])
    no_prov["rented_units_per_run"]["provenance"] = "   "
    with pytest.raises(OPT.OnPremTrainingError) as exc_prov:
        OPT.evaluate_and_record_proposal(
            opt_cfg,
            study_id="dm-sov-07-no-prov",
            candidate_name="bad",
            workload=base["workload"],
            cost_inputs=no_prov,
            actor=lead,
        )
    assert exc_prov.value.reason_code == "missing_provenance"

    # Negative numeric value or unsafe study_id fails closed
    neg_cost = copy.deepcopy(base["cost_inputs"])
    neg_cost["runs_per_month"]["value"] = -5
    with pytest.raises(OPT.OnPremTrainingError) as exc_val:
        OPT.evaluate_and_record_proposal(
            opt_cfg,
            study_id="dm-sov-07-neg",
            candidate_name="bad",
            workload=base["workload"],
            cost_inputs=neg_cost,
            actor=lead,
        )
    assert exc_val.value.reason_code == "invalid_figure_value"

    with pytest.raises(OPT.OnPremTrainingError) as exc_id:
        OPT.evaluate_and_record_proposal(
            opt_cfg,
            study_id="../escape",
            candidate_name="bad",
            workload=base["workload"],
            cost_inputs=base["cost_inputs"],
            actor=lead,
        )
    assert exc_id.value.reason_code == "invalid_study_id"

    # Idempotency: second run with identical inputs returns idempotent_replay=True and appends nothing
    first = OPT.evaluate_and_record_proposal(
        opt_cfg,
        study_id="dm-sov-07-idem",
        candidate_name="existing_unified_32gib_slot",
        workload=base["workload"],
        cost_inputs=base["cost_inputs"],
        actor=lead,
    )
    assert first["idempotent_replay"] is False
    second = OPT.evaluate_and_record_proposal(
        opt_cfg,
        study_id="dm-sov-07-idem",
        candidate_name="existing_unified_32gib_slot",
        workload=base["workload"],
        cost_inputs=base["cost_inputs"],
        actor=lead,
    )
    assert second["idempotent_replay"] is True
    assert second["proposal_sha256"] == first["proposal_sha256"]
    assert OPT.verify_audit_chain(opt_cfg, actor=lead)["entries"] == 1

    # Conflicting inputs on existing study_id fail closed without overwriting
    mutated_cost = copy.deepcopy(base["cost_inputs"])
    mutated_cost["runs_per_month"]["value"] = 60.0
    with pytest.raises(OPT.OnPremTrainingError) as exc_conf:
        OPT.evaluate_and_record_proposal(
            opt_cfg,
            study_id="dm-sov-07-idem",
            candidate_name="existing_unified_32gib_slot",
            workload=base["workload"],
            cost_inputs=mutated_cost,
            actor=lead,
        )
    assert exc_conf.value.reason_code == "study_id_conflict"


def test_owner_approval_no_install_gate_rbac_and_io_budget(tmp_path):
    from orchestrator.decision_llm import on_prem_training as OPT

    assert auth.can("lead", "onprem.training.propose")
    assert auth.can("orchestrator", "onprem.training.propose")
    assert auth.can("trainer", "onprem.training.evaluate")
    assert not auth.can("trainer", "onprem.training.propose")
    assert not auth.can("viewer", "onprem.training.evaluate")
    assert not auth.can("orchestrator", "onprem.training.install")
    assert auth.can("lead", "onprem.training.install")

    cfg = cfg_mod.load(None, env={})
    opt_cfg = copy.deepcopy(cfg["on_prem_training"])
    opt_cfg["proposals_dir"] = str(tmp_path / "proposals")
    opt_cfg["audit_log"] = str(tmp_path / "audit.jsonl")

    viewer = {"user": "ro-user", "role": "viewer"}
    trainer = {"user": "ml-trainer", "role": "trainer"}
    lead = {"user": "eng-lead", "role": "lead"}
    base = OPT.repo_measured_baseline_candidates()["existing_unified_32gib_slot"]

    # Viewer and trainer cannot record an owner proposal
    with pytest.raises(PermissionError):
        OPT.evaluate_and_record_proposal(
            opt_cfg,
            study_id="dm-sov-07-unauth",
            candidate_name="existing_unified_32gib_slot",
            workload=base["workload"],
            cost_inputs=base["cost_inputs"],
            actor=viewer,
        )
    with pytest.raises(PermissionError):
        OPT.evaluate_and_record_proposal(
            opt_cfg,
            study_id="dm-sov-07-unauth2",
            candidate_name="existing_unified_32gib_slot",
            workload=base["workload"],
            cost_inputs=base["cost_inputs"],
            actor=trainer,
        )

    proposal = OPT.evaluate_and_record_proposal(
        opt_cfg,
        study_id="dm-sov-07-gate",
        candidate_name="existing_unified_32gib_slot",
        workload=base["workload"],
        cost_inputs=base["cost_inputs"],
        actor=lead,
    )

    # 1) Default config (allow_install=False) ALWAYS blocks installation even with an approval object
    valid_owner_approval = {
        "approval_id": "own-app-2027-01-01",
        "approved_by": "owner-principal",
        "approved_by_role": "owner",
        "approved_at_utc": "2027-01-01T00:00:00Z",
        "proposal_sha256": proposal["proposal_sha256"],
    }
    with pytest.raises(OPT.OnPremTrainingError) as exc_disabled:
        OPT.assert_install_authorized(
            opt_cfg,
            study_id="dm-sov-07-gate",
            owner_approval=valid_owner_approval,
            actor=lead,
        )
    assert exc_disabled.value.reason_code == "install_disabled"

    # 2) Even if config enables allow_install + approved_by_owner, missing/non-owner/self-approval/wrong-hash fail closed
    approved_cfg = copy.deepcopy(opt_cfg)
    approved_cfg["allow_install"] = True
    approved_cfg["owner_approval_status"] = "approved_by_owner"

    with pytest.raises(OPT.OnPremTrainingError) as exc_self:
        OPT.assert_install_authorized(
            approved_cfg,
            study_id="dm-sov-07-gate",
            owner_approval={**valid_owner_approval, "approved_by": "eng-lead"},
            actor=lead,
        )
    assert exc_self.value.reason_code == "self_approval_forbidden"

    with pytest.raises(OPT.OnPremTrainingError) as exc_role:
        OPT.assert_install_authorized(
            approved_cfg,
            study_id="dm-sov-07-gate",
            owner_approval={**valid_owner_approval, "approved_by_role": "lead"},
            actor=lead,
        )
    assert exc_role.value.reason_code == "owner_approval_required"

    with pytest.raises(OPT.OnPremTrainingError) as exc_sha:
        OPT.assert_install_authorized(
            approved_cfg,
            study_id="dm-sov-07-gate",
            owner_approval={**valid_owner_approval, "proposal_sha256": "0" * 64},
            actor=lead,
        )
    assert exc_sha.value.reason_code == "proposal_hash_mismatch"

    # 3) Verified owner approval on a GO_PENDING_OWNER_APPROVAL proposal passes authorization check without installing anything
    gate_ok = OPT.assert_install_authorized(
        approved_cfg,
        study_id="dm-sov-07-gate",
        owner_approval=valid_owner_approval,
        actor=lead,
    )
    assert gate_ok["authorized"] is True
    assert gate_ok["installed"] is False

    # 4) I/O budget overrun fails closed
    tight_cfg = copy.deepcopy(opt_cfg)
    tight_cfg["io_budget"] = {"max_reads": 1, "max_writes": 0, "max_network_calls": 0, "max_latency_ms": 500}
    with pytest.raises(OPT.OnPremTrainingError) as exc_budget:
        OPT.evaluate_and_record_proposal(
            tight_cfg,
            study_id="dm-sov-07-tight",
            candidate_name="existing_unified_32gib_slot",
            workload=base["workload"],
            cost_inputs=base["cost_inputs"],
            actor=lead,
        )
    assert exc_budget.value.reason_code == "io_budget_exceeded"

    # 5) Remaining fail-closed validation branches: figure shapes, non-GO install, missing proposal, audit tamper
    with pytest.raises(OPT.OnPremTrainingError) as exc_shape:
        OPT.validate_measured_figure("x", "not-a-dict")
    assert exc_shape.value.reason_code == "invalid_figure_shape"

    with pytest.raises(OPT.OnPremTrainingError) as exc_unit:
        OPT.validate_measured_figure("x", {"value": 1.0, "unit": "", "source_type": "measured", "provenance": "repo:1"})
    assert exc_unit.value.reason_code == "missing_unit"

    with pytest.raises(OPT.OnPremTrainingError) as exc_bool:
        OPT.validate_measured_figure("x", {"value": True, "unit": "u", "source_type": "measured", "provenance": "repo:1"})
    assert exc_bool.value.reason_code == "invalid_figure_value"

    with pytest.raises(OPT.OnPremTrainingError) as exc_bundle:
        OPT.compute_vram_sizing("not-a-mapping")  # type: ignore[arg-type]
    assert exc_bundle.value.reason_code == "invalid_figure_bundle"

    with pytest.raises(OPT.OnPremTrainingError) as exc_miss:
        OPT.compute_vram_sizing({})
    assert exc_miss.value.reason_code == "missing_figure"

    # OpEx >= rented cost yields breakeven_months is None
    high_opex = copy.deepcopy(base["cost_inputs"])
    high_opex["hardware_capex_usd"]["value"] = 1000.0
    high_opex["maintenance_usd_per_month"]["value"] = 500.0
    assert OPT.compute_tco_and_breakeven(high_opex)["breakeven_months"] is None

    with pytest.raises(OPT.OnPremTrainingError) as exc_cand:
        OPT.evaluate_and_record_proposal(
            opt_cfg,
            study_id="dm-sov-07-nocand",
            candidate_name="  ",
            workload=base["workload"],
            cost_inputs=base["cost_inputs"],
            actor=lead,
        )
    assert exc_cand.value.reason_code == "invalid_candidate"

    with pytest.raises(OPT.OnPremTrainingError) as exc_noapp:
        OPT.assert_install_authorized(approved_cfg, study_id="dm-sov-07-gate", owner_approval=None, actor=lead)
    assert exc_noapp.value.reason_code == "owner_approval_required"

    with pytest.raises(OPT.OnPremTrainingError) as exc_badsha:
        OPT.assert_install_authorized(
            approved_cfg,
            study_id="dm-sov-07-gate",
            owner_approval={**valid_owner_approval, "proposal_sha256": "short"},
            actor=lead,
        )
    assert exc_badsha.value.reason_code == "invalid_proposal_hash"

    with pytest.raises(OPT.OnPremTrainingError) as exc_missing_prop:
        OPT.assert_install_authorized(
            approved_cfg,
            study_id="dm-sov-07-nonexistent",
            owner_approval=valid_owner_approval,
            actor=lead,
        )
    assert exc_missing_prop.value.reason_code == "proposal_missing"

    no_go_cand = OPT.repo_measured_baseline_candidates()["dedicated_48gib_gpu_purchase"]
    no_go_prop = OPT.evaluate_and_record_proposal(
        opt_cfg,
        study_id="dm-sov-07-nogo",
        candidate_name="dedicated_48gib_gpu_purchase",
        workload=no_go_cand["workload"],
        cost_inputs=no_go_cand["cost_inputs"],
        actor=lead,
    )
    with pytest.raises(OPT.OnPremTrainingError) as exc_notgo:
        OPT.assert_install_authorized(
            approved_cfg,
            study_id="dm-sov-07-nogo",
            owner_approval={**valid_owner_approval, "proposal_sha256": no_go_prop["proposal_sha256"]},
            actor=lead,
        )
    assert exc_notgo.value.reason_code == "proposal_not_go"

    # Tampered audit chain fails closed
    audit_file = pathlib.Path(opt_cfg["audit_log"])
    audit_file.write_text(audit_file.read_text(encoding="utf-8").replace("dm-sov-07-gate", "tampered-id"), encoding="utf-8")
    with pytest.raises(OPT.OnPremTrainingError) as exc_tamper:
        OPT.verify_audit_chain(opt_cfg, actor=lead)
    assert exc_tamper.value.reason_code == "audit_chain_tampered"
