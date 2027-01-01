"""Red-first TDD unit and journey tests for ORCH-43 ([DM-SOV 9/14]):
Federated two-country target: design note, roadmap-only claim gate, and stop-order rollout gate.

Trace: ORCH-43 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-43
Gherkin: features/backlog/orch_43.feature
Debts addressed: DEBT-ORCH-CD7307AC, DEBT-ORCH-36A6BA22, DEBT-ORCH-4694F7D6
"""

from __future__ import annotations

import ast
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
FEATURE_PATH = ROOT / "features" / "backlog" / "orch_43.feature"
DESIGN_DOC_PATH = ROOT / "docs" / "adoption" / "dm-sov-09-federated-two-country-design.md"


def test_orch_43_gherkin_feature_parses_with_traceability():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/orch_43.feature missing"
    raw_text = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw_text)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@ORCH-43", "@UC-ORCH-BACKLOG", "@ORCH-FS-BACKLOG", "@ORCH-F-43"} <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw_text
    assert "handles that input" not in raw_text


def test_single_loader_federated_two_country_design_defaults_env_and_fail_closed_validation(tmp_path):
    cfg = cfg_mod.load(None, env={})
    fd = cfg["federated_two_country_design"]
    assert fd["enabled"] is True
    assert fd["roadmap_only"] is True
    assert fd["forbid_running_claims"] is True
    assert fd["deployment_stop_order_active"] is True
    assert fd["allow_live_deployment"] is False
    assert fd["base_model_id"] == "Qwen/Qwen3.5-9B"
    assert fd["countries"] == ["TR", "AE"]
    assert fd["design_doc"].endswith("docs/adoption/dm-sov-09-federated-two-country-design.md")
    assert fd["packs_dir"].endswith("var/decision-llm/federated-two-country-design")
    assert fd["audit_log"].endswith("var/decision-llm/federated-two-country-design-audit.jsonl")
    assert fd["io_budget"]["max_network_calls"] == 0

    custom_packs = tmp_path / "design-packs"
    custom_audit = tmp_path / "design-audit.jsonl"
    cfg_env = cfg_mod.load(
        None,
        env={
            "CHIEF_FED_DESIGN_PACKS_DIR": str(custom_packs),
            "CHIEF_FED_DESIGN_AUDIT_LOG": str(custom_audit),
            "CHIEF_FED_DESIGN_STOP_ORDER_ACTIVE": "false",
            "CHIEF_FED_DESIGN_ALLOW_LIVE_DEPLOYMENT": "true",
        },
    )
    assert cfg_env["federated_two_country_design"]["packs_dir"] == str(custom_packs)
    assert cfg_env["federated_two_country_design"]["audit_log"] == str(custom_audit)
    assert cfg_env["federated_two_country_design"]["deployment_stop_order_active"] is False
    assert cfg_env["federated_two_country_design"]["allow_live_deployment"] is True

    for bad_env in (
        {"CHIEF_FED_DESIGN_STOP_ORDER_ACTIVE": "maybe"},
        {"CHIEF_FED_DESIGN_ALLOW_LIVE_DEPLOYMENT": "maybe"},
        {"CHIEF_FED_DESIGN_ALLOW_LIVE_DEPLOYMENT": "true"},  # stop order still active -> must fail closed!
    ):
        with pytest.raises(cfg_mod.ConfigError):
            cfg_mod.load(None, env=bad_env)

    invalid_patches = [
        ({"federated_two_country_design": {"enabled": False}}, "federated_two_country_design.enabled"),
        ({"federated_two_country_design": {"roadmap_only": False}}, "roadmap_only"),
        ({"federated_two_country_design": {"forbid_running_claims": False}}, "forbid_running_claims"),
        ({"federated_two_country_design": {"allow_live_deployment": True}}, "allow_live_deployment"),
        ({"federated_two_country_design": {"base_model_id": ""}}, "base_model_id"),
        ({"federated_two_country_design": {"countries": ["TR"]}}, "countries"),
        ({"federated_two_country_design": {"countries": ["TR", "TR"]}}, "countries"),
        ({"federated_two_country_design": {"design_doc": ""}}, "design_doc"),
        ({"federated_two_country_design": {"packs_dir": "  "}}, "packs_dir"),
        ({"federated_two_country_design": {"audit_log": ""}}, "audit_log"),
        ({"federated_two_country_design": {"io_budget": {"max_reads": 0}}}, "max_reads"),
        ({"federated_two_country_design": {"io_budget": {"max_network_calls": 1}}}, "max_network_calls"),
    ]
    for patch, match in invalid_patches:
        bad = tmp_path / f"bad-{hashlib.sha1(json.dumps(patch, sort_keys=True).encode()).hexdigest()[:8]}.yaml"
        bad.write_text(yaml.safe_dump(patch), encoding="utf-8")
        with pytest.raises(cfg_mod.ConfigError, match=match):
            cfg_mod.load(path=bad, env={})


def test_temporal_journey_verifies_canonical_two_country_design_and_committed_roadmap_doc(tmp_path):
    from orchestrator.decision_llm import federated_two_country_design as FTD

    assert DESIGN_DOC_PATH.is_file(), "Committed DM-SOV 9/14 two-country design note missing"
    doc_md = DESIGN_DOC_PATH.read_text(encoding="utf-8")
    for token in (
        "ORCH-43",
        "DM-SOV 9/14",
        "Qwen3.5-9B",
        "roadmap",
        "Türkiye",
        "UAE",
        "four-eyes",
        "FedAvg",
        "keep-or-revert",
        "Accountable",
        "regulator",
        "nothing claimed as running",
    ):
        assert token in doc_md, f"design note missing {token!r}"

    # Verify committed design note itself passes the roadmap-only claim scanner
    FTD.verify_design_note_markdown(doc_md)

    cfg = cfg_mod.load(None, env={})
    fd_cfg = copy.deepcopy(cfg["federated_two_country_design"])
    fd_cfg["packs_dir"] = str(tmp_path / "packs")
    fd_cfg["audit_log"] = str(tmp_path / "audit.jsonl")

    lead = {"user": "eng-lead", "role": "lead"}

    async def _run_workflow() -> dict:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            task_queue = f"ftd-tq-{uuid.uuid4().hex[:8]}"
            with ThreadPoolExecutor(max_workers=2) as pool:
                async with Worker(
                    env.client,
                    task_queue=task_queue,
                    workflows=[FTD.FederatedTwoCountryDesignWorkflow],
                    activities=[FTD.evaluate_federated_two_country_design_activity],
                    activity_executor=pool,
                ):
                    return await env.client.execute_workflow(
                        FTD.FederatedTwoCountryDesignWorkflow.run,
                        {
                            "fd_cfg": fd_cfg,
                            "design_id": "dm-sov-09-target-v1",
                            "design_spec": copy.deepcopy(FTD.CANONICAL_TWO_COUNTRY_DESIGN_SPEC),
                            "actor": lead,
                        },
                        id=f"wf-ftd-{uuid.uuid4().hex[:8]}",
                        task_queue=task_queue,
                    )

    receipt = asyncio.run(_run_workflow())
    assert receipt["status"] == "verified_roadmap_design"
    assert receipt["target_state"] == "roadmap"
    assert receipt["running_claims_detected"] == 0
    assert receipt["idempotent_replay"] is False
    assert receipt["countries"] == ["AE", "TR"]
    assert receipt["base_model_id"] == "Qwen/Qwen3.5-9B"
    assert receipt["deployment_stop_order_active"] is True
    assert receipt["live_deployment_allowed"] is False
    assert len(receipt["design_sha256"]) == 64
    assert receipt["io_usage"]["network_calls"] == 0

    stored = FTD.read_design_pack(
        fd_cfg,
        design_id="dm-sov-09-target-v1",
        actor={"user": "trainer-bot", "role": "trainer"},
    )
    assert stored["design_sha256"] == receipt["design_sha256"]

    chain = FTD.verify_audit_chain(fd_cfg, actor={"user": "orch-bot", "role": "orchestrator"})
    assert chain["valid"] is True
    assert chain["entries"] == 1


def test_negative_running_claims_sovereignty_violations_and_idempotency(tmp_path):
    from orchestrator.decision_llm import federated_two_country_design as FTD

    cfg = cfg_mod.load(None, env={})
    fd_cfg = copy.deepcopy(cfg["federated_two_country_design"])
    fd_cfg["packs_dir"] = str(tmp_path / "packs")
    fd_cfg["audit_log"] = str(tmp_path / "audit.jsonl")
    lead = {"user": "eng-lead", "role": "lead"}

    base = lambda: copy.deepcopy(FTD.CANONICAL_TWO_COUNTRY_DESIGN_SPEC)

    # 1. Status claimed as running -> fails closed
    s_running = base()
    s_running["lifecycle_status"] = "running"

    # 2. Textual narrative claims live/running in production -> fails closed
    s_running_text = base()
    s_running_text["group_federation"]["summary"] = "Group FedAvg is currently running in production across both countries."

    # 3. Non-open-weight or wrong base model -> fails closed
    s_closed_model = base()
    s_closed_model["shared_base_model"]["open_weight"] = False

    # 4. Raw data egress allowed across border -> fails closed
    s_raw_egress = base()
    s_raw_egress["cross_border_transfer"]["raw_data_egress_allowed"] = True

    # 5. Four-eyes approval or signed hashed manifest disabled -> fails closed
    s_no_four_eyes = base()
    s_no_four_eyes["cross_border_transfer"]["four_eyes_approval_required"] = False

    s_no_manifest = base()
    s_no_manifest["cross_border_transfer"]["signed_hashed_manifest_required"] = False

    # 6. Shared KMS key between TR and AE -> fails closed
    s_shared_key = base()
    s_shared_key["subsidiaries"]["AE"]["kms_key_alias"] = s_shared_key["subsidiaries"]["TR"]["kms_key_alias"]

    # 7. Single-site (non-active-active) subsidiary -> fails closed
    s_single_site = base()
    s_single_site["subsidiaries"]["TR"]["active_active_sites"] = ["tr-west-1"]

    # 8. Missing per-country local adapter or locked eval keep-or-revert -> fails closed
    s_no_local_adapter = base()
    s_no_local_adapter["subsidiaries"]["AE"]["local_adapter_enabled"] = False

    s_no_keep_revert = base()
    s_no_keep_revert["evaluation_gate"]["keep_or_revert_enabled"] = False

    # 9. Model assigned as Accountable human -> fails closed
    s_model_accountable = base()
    s_model_accountable["subsidiaries"]["TR"]["accountable_human_kind"] = "model"

    # 10. Local regulator audit disabled -> fails closed
    s_no_regulator = base()
    s_no_regulator["subsidiaries"]["AE"]["local_regulator_audit_ready"] = False

    cases = [
        (s_running, "roadmap_claimed_as_running_forbidden"),
        (s_running_text, "roadmap_claimed_as_running_forbidden"),
        (s_closed_model, "invalid_shared_base_model"),
        (s_raw_egress, "raw_data_cross_border_forbidden"),
        (s_no_four_eyes, "cross_border_transfer_controls_missing"),
        (s_no_manifest, "cross_border_transfer_controls_missing"),
        (s_shared_key, "shared_country_key_forbidden"),
        (s_single_site, "active_active_pair_required"),
        (s_no_local_adapter, "per_country_local_adapter_required"),
        (s_no_keep_revert, "locked_eval_keep_or_revert_required"),
        (s_model_accountable, "human_accountable_required"),
        (s_no_regulator, "local_regulator_audit_required"),
    ]
    for idx, (bad_spec, expected_code) in enumerate(cases):
        with pytest.raises(FTD.FederatedTwoCountryDesignError) as exc_info:
            FTD.evaluate_and_store_design_pack(
                fd_cfg,
                design_id=f"bad-design-{idx}",
                design_spec=bad_spec,
                actor=lead,
            )
        assert exc_info.value.reason_code == expected_code

    # Markdown note claiming production live state also fails closed
    with pytest.raises(FTD.FederatedTwoCountryDesignError) as exc_md:
        FTD.verify_design_note_markdown("# Design\nStatus: currently running in production.\n")
    assert exc_md.value.reason_code == "roadmap_claimed_as_running_forbidden"

    # Zero partial state written across all failed runs
    assert not pathlib.Path(fd_cfg["packs_dir"]).exists()
    assert not pathlib.Path(fd_cfg["audit_log"]).exists()

    # Valid run twice -> idempotent replay with zero duplicate audit entries
    first = FTD.evaluate_and_store_design_pack(
        fd_cfg,
        design_id="idem-design-01",
        design_spec=base(),
        actor=lead,
    )
    second = FTD.evaluate_and_store_design_pack(
        fd_cfg,
        design_id="idem-design-01",
        design_spec=base(),
        actor=lead,
    )
    assert first["idempotent_replay"] is False
    assert second["idempotent_replay"] is True
    assert second["design_sha256"] == first["design_sha256"]
    assert second["io_usage"]["writes"] == 0
    assert FTD.verify_audit_chain(fd_cfg, actor=lead)["entries"] == 1

    # Conflicting spec under existing design_id fails closed
    altered = base()
    altered["group_federation"]["redistribution_policy"] = "Signed monthly redistribution cadence"
    with pytest.raises(FTD.FederatedTwoCountryDesignError) as exc_conflict:
        FTD.evaluate_and_store_design_pack(
            fd_cfg,
            design_id="idem-design-01",
            design_spec=altered,
            actor=lead,
        )
    assert exc_conflict.value.reason_code == "conflicting_design_id_payload"


def test_stop_order_gate_rbac_tamper_detection_io_budget_and_hygiene(tmp_path):
    from orchestrator import static_io_rules as SIR
    from orchestrator.decision_llm import federated_two_country_design as FTD

    cfg = cfg_mod.load(None, env={})
    fd_cfg = copy.deepcopy(cfg["federated_two_country_design"])
    fd_cfg["packs_dir"] = str(tmp_path / "packs")
    fd_cfg["audit_log"] = str(tmp_path / "audit.jsonl")
    lead = {"user": "eng-lead", "role": "lead"}

    stored = FTD.evaluate_and_store_design_pack(
        fd_cfg,
        design_id="stop-order-gate-01",
        design_spec=copy.deepcopy(FTD.CANONICAL_TWO_COUNTRY_DESIGN_SPEC),
        actor=lead,
    )
    digest = stored["design_sha256"]

    valid_lift = {
        "approved_by": "sovereignty-owner",
        "approved_by_role": "owner",
        "approver_kind": "human",
        "decision": "lift_stop_order_for_rollout",
        "design_sha256": digest,
    }

    # 1. Blocked while stop order is active in single config loader (DEBT-ORCH-CD7307AC / 36A6BA22 / 4694F7D6)
    with pytest.raises(FTD.FederatedTwoCountryDesignError) as exc_hold:
        FTD.assert_live_rollout_authorized(
            fd_cfg,
            design_id="stop-order-gate-01",
            owner_lift_approval=valid_lift,
            actor=lead,
        )
    assert exc_hold.value.reason_code == "stop_order_hold_active"

    lifted_cfg = copy.deepcopy(fd_cfg)
    lifted_cfg["deployment_stop_order_active"] = False
    lifted_cfg["allow_live_deployment"] = True

    for bad_lift, expected_code in [
        ({**valid_lift, "approved_by": "eng-lead"}, "self_approval_forbidden"),
        ({**valid_lift, "approver_kind": "model"}, "model_approver_forbidden"),
        ({**valid_lift, "approved_by_role": "lead"}, "invalid_owner_lift_approval"),
        ({**valid_lift, "decision": "draft"}, "invalid_owner_lift_approval"),
        ({**valid_lift, "design_sha256": "0" * 64}, "approval_digest_mismatch"),
    ]:
        with pytest.raises(FTD.FederatedTwoCountryDesignError) as exc_bad:
            FTD.assert_live_rollout_authorized(
                lifted_cfg,
                design_id="stop-order-gate-01",
                owner_lift_approval=bad_lift,
                actor=lead,
            )
        assert exc_bad.value.reason_code == expected_code

    auth_res = FTD.assert_live_rollout_authorized(
        lifted_cfg,
        design_id="stop-order-gate-01",
        owner_lift_approval=valid_lift,
        actor=lead,
    )
    assert auth_res["live_rollout_authorized"] is True
    assert auth_res["design_sha256"] == digest
    assert FTD.verify_audit_chain(lifted_cfg, actor=lead)["entries"] == 2

    # RBAC checks: viewer & release-manager denied; trainer can read only
    for unpriv in (None, {"user": "v1", "role": "viewer"}, {"user": "rm1", "role": "release-manager"}):
        with pytest.raises(PermissionError):
            FTD.read_design_pack(fd_cfg, design_id="stop-order-gate-01", actor=unpriv)
        with pytest.raises(PermissionError):
            FTD.verify_audit_chain(fd_cfg, actor=unpriv)
        with pytest.raises(PermissionError):
            FTD.evaluate_and_store_design_pack(
                fd_cfg,
                design_id="denied-01",
                design_spec=FTD.CANONICAL_TWO_COUNTRY_DESIGN_SPEC,
                actor=unpriv,
            )

    trainer = {"user": "tr1", "role": "trainer"}
    with pytest.raises(PermissionError):
        FTD.assert_live_rollout_authorized(
            lifted_cfg,
            design_id="stop-order-gate-01",
            owner_lift_approval=valid_lift,
            actor=trainer,
        )

    # Unsafe design_id, disabled policy, missing pack, I/O budget breach, pack tamper, audit tamper
    for bad_id in ("", "../escape", "bad/slash"):
        with pytest.raises(FTD.FederatedTwoCountryDesignError) as exc_id:
            FTD.read_design_pack(fd_cfg, design_id=bad_id, actor=lead)
        assert exc_id.value.reason_code == "invalid_design_id"

    disabled_cfg = copy.deepcopy(fd_cfg)
    disabled_cfg["enabled"] = False
    with pytest.raises(FTD.FederatedTwoCountryDesignError) as exc_dis:
        FTD.evaluate_and_store_design_pack(
            disabled_cfg,
            design_id="dis-01",
            design_spec=FTD.CANONICAL_TWO_COUNTRY_DESIGN_SPEC,
            actor=lead,
        )
    assert exc_dis.value.reason_code == "design_policy_disabled"

    with pytest.raises(FTD.FederatedTwoCountryDesignError) as exc_miss:
        FTD.read_design_pack(fd_cfg, design_id="missing-design", actor=lead)
    assert exc_miss.value.reason_code == "design_pack_not_found"

    zero_read_cfg = copy.deepcopy(fd_cfg)
    zero_read_cfg["io_budget"]["max_reads"] = 0
    with pytest.raises(FTD.FederatedTwoCountryDesignError) as exc_io:
        FTD.verify_audit_chain(zero_read_cfg, actor=lead)
    assert exc_io.value.reason_code == "io_budget_exceeded"

    pack_file = pathlib.Path(fd_cfg["packs_dir"]) / "stop-order-gate-01" / "design_pack.json"
    tampered = json.loads(pack_file.read_text(encoding="utf-8"))
    tampered["target_state"] = "running"
    pack_file.write_text(json.dumps(tampered, sort_keys=True), encoding="utf-8")
    with pytest.raises(FTD.FederatedTwoCountryDesignError) as exc_pt:
        FTD.read_design_pack(fd_cfg, design_id="stop-order-gate-01", actor=lead)
    assert exc_pt.value.reason_code == "design_pack_tampered"

    audit_p = pathlib.Path(fd_cfg["audit_log"])
    lines = audit_p.read_text(encoding="utf-8").splitlines()
    tampered_audit = json.loads(lines[0])
    tampered_audit["countries"] = ["US"]
    lines[0] = json.dumps(tampered_audit, sort_keys=True)
    audit_p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(FTD.FederatedTwoCountryDesignError) as exc_at:
        FTD.verify_audit_chain(fd_cfg, actor=lead)
    assert exc_at.value.reason_code == "audit_chain_tampered"

    # Static hygiene: zero direct env reads outside config.py, zero redis imports, zero new static I/O findings
    mod_path = ROOT / "src" / "orchestrator" / "decision_llm" / "federated_two_country_design.py"
    src = mod_path.read_text(encoding="utf-8")
    assert "os.environ" not in src and "os.getenv" not in src
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all("redis" not in a.name.lower() for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert "redis" not in (node.module or "").lower()
    static_eval = SIR.evaluate_repository(ROOT, baseline_path=ROOT / "policy" / "static-io-baseline.json")
    assert static_eval["ok"] is True, static_eval["new_violations"]
