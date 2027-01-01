"""Red-first TDD unit and journey tests for ORCH-46 ([DM-SOV 12/14]):
Group and country RACI for the federated target.

Trace: ORCH-46 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-46
Gherkin: features/backlog/orch_46.feature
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
FEATURE_PATH = ROOT / "features" / "backlog" / "orch_46.feature"
RACI_DOC_PATH = ROOT / "docs" / "adoption" / "dm-sov-12-federated-target-raci.md"


def test_orch_46_gherkin_feature_parses_with_traceability():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/orch_46.feature missing"
    raw_text = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw_text)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@ORCH-46", "@UC-ORCH-BACKLOG", "@ORCH-FS-BACKLOG", "@ORCH-F-46"} <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw_text
    assert "handles that input" not in raw_text


def test_single_loader_federated_raci_defaults_env_and_fail_closed_validation(tmp_path):
    cfg = cfg_mod.load(None, env={})
    fr = cfg["federated_raci"]
    assert fr["enabled"] is True
    assert fr["forbid_model_accountable"] is True
    assert fr["require_single_human_accountable_per_row"] is True
    assert fr["owner_review_status"] == "pending_owner_review"
    assert fr["allow_article_use"] is False
    assert fr["required_countries"] == ["AE", "TR"]
    assert fr["raci_doc"].endswith("docs/adoption/dm-sov-12-federated-target-raci.md")
    assert fr["packs_dir"].endswith("var/decision-llm/federated-raci-packs")
    assert fr["audit_log"].endswith("var/decision-llm/federated-raci-audit.jsonl")
    assert fr["io_budget"]["max_network_calls"] == 0

    custom_packs = tmp_path / "raci-packs"
    custom_audit = tmp_path / "raci-audit.jsonl"
    cfg_env = cfg_mod.load(
        None,
        env={
            "CHIEF_FEDERATED_RACI_PACKS_DIR": str(custom_packs),
            "CHIEF_FEDERATED_RACI_AUDIT_LOG": str(custom_audit),
            "CHIEF_FEDERATED_RACI_COUNTRIES": "AE,TR,DE",
            "CHIEF_FEDERATED_RACI_OWNER_REVIEW_STATUS": "reviewed_by_owner",
            "CHIEF_FEDERATED_RACI_ALLOW_ARTICLE_USE": "true",
        },
    )
    assert cfg_env["federated_raci"]["packs_dir"] == str(custom_packs)
    assert cfg_env["federated_raci"]["audit_log"] == str(custom_audit)
    assert cfg_env["federated_raci"]["required_countries"] == ["AE", "TR", "DE"]
    assert cfg_env["federated_raci"]["owner_review_status"] == "reviewed_by_owner"
    assert cfg_env["federated_raci"]["allow_article_use"] is True

    with pytest.raises(cfg_mod.ConfigError):
        cfg_mod.load(None, env={"CHIEF_FEDERATED_RACI_ALLOW_ARTICLE_USE": "maybe"})

    invalid_patches = [
        ({"federated_raci": {"enabled": False}}, "federated_raci.enabled"),
        ({"federated_raci": {"forbid_model_accountable": False}}, "forbid_model_accountable"),
        (
            {"federated_raci": {"require_single_human_accountable_per_row": False}},
            "require_single_human_accountable_per_row",
        ),
        ({"federated_raci": {"owner_review_status": "bogus_status"}}, "owner_review_status"),
        ({"federated_raci": {"allow_article_use": True}}, "allow_article_use"),
        ({"federated_raci": {"required_countries": ["AE"]}}, "required_countries"),
        ({"federated_raci": {"required_countries": ["AE", "AE"]}}, "required_countries"),
        ({"federated_raci": {"required_countries": ["AE", "bad"]}}, "required_countries"),
        ({"federated_raci": {"packs_dir": "  "}}, "packs_dir"),
        ({"federated_raci": {"audit_log": ""}}, "audit_log"),
        ({"federated_raci": {"raci_doc": ""}}, "raci_doc"),
        ({"federated_raci": {"io_budget": {"max_reads": 0}}}, "max_reads"),
        ({"federated_raci": {"io_budget": {"max_network_calls": 1}}}, "max_network_calls"),
    ]
    for patch, match in invalid_patches:
        bad = tmp_path / f"bad-{hashlib.sha1(json.dumps(patch, sort_keys=True).encode()).hexdigest()[:8]}.yaml"
        bad.write_text(yaml.safe_dump(patch), encoding="utf-8")
        with pytest.raises(cfg_mod.ConfigError, match=match):
            cfg_mod.load(path=bad, env={})


def test_temporal_journey_verifies_canonical_group_and_country_raci_and_committed_chart(tmp_path):
    from orchestrator.decision_llm import federated_raci as FR

    assert RACI_DOC_PATH.is_file(), "Committed DM-SOV 12/14 RACI chart missing"
    doc_md = RACI_DOC_PATH.read_text(encoding="utf-8")
    for token in (
        "ORCH-46",
        "DM-SOV 12/14",
        "GROUP",
        "AE",
        "TR",
        "pending_owner_review",
        "decision_llm_model",
        "model_accountable_forbidden",
    ):
        assert token in doc_md
    for row in FR.DEFAULT_FEDERATED_RACI_ROWS:
        assert row["row_id"] in doc_md

    cfg = cfg_mod.load(None, env={})
    raci_cfg = copy.deepcopy(cfg["federated_raci"])
    raci_cfg["packs_dir"] = str(tmp_path / "packs")
    raci_cfg["audit_log"] = str(tmp_path / "audit.jsonl")

    lead = {"user": "eng-lead", "role": "lead"}

    async def _run_workflow() -> dict:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            task_queue = f"raci-tq-{uuid.uuid4().hex[:8]}"
            with ThreadPoolExecutor(max_workers=2) as pool:
                async with Worker(
                    env.client,
                    task_queue=task_queue,
                    workflows=[FR.FederatedTargetRaciWorkflow],
                    activities=[FR.evaluate_federated_raci_activity],
                    activity_executor=pool,
                ):
                    return await env.client.execute_workflow(
                        FR.FederatedTargetRaciWorkflow.run,
                        {
                            "raci_cfg": raci_cfg,
                            "pack_id": "dm-sov-12-baseline-v1",
                            "stakeholders": copy.deepcopy(FR.DEFAULT_FEDERATED_RACI_STAKEHOLDERS),
                            "rows": copy.deepcopy(FR.DEFAULT_FEDERATED_RACI_ROWS),
                            "actor": lead,
                        },
                        id=f"wf-raci-{uuid.uuid4().hex[:8]}",
                        task_queue=task_queue,
                    )

    receipt = asyncio.run(_run_workflow())
    assert receipt["status"] == "verified_human_accountable"
    assert receipt["idempotent_replay"] is False
    assert receipt["human_accountable_every_row"] is True
    assert receipt["model_accountable_count"] == 0
    assert receipt["scopes_covered"] == ["AE", "GROUP", "TR"]
    assert receipt["article_use_allowed"] is False
    assert receipt["owner_review_status"] == "pending_owner_review"
    assert "| Row ID |" in receipt["markdown_table"]
    assert len(receipt["raci_sha256"]) == 64
    assert receipt["io_usage"]["network_calls"] == 0

    stored = FR.read_raci_pack(
        raci_cfg,
        pack_id="dm-sov-12-baseline-v1",
        actor={"user": "trainer-bot", "role": "trainer"},
    )
    assert stored["raci_sha256"] == receipt["raci_sha256"]
    assert all(len(r["accountable"]) == 1 for r in stored["rows"])

    chain = FR.verify_audit_chain(raci_cfg, actor={"user": "orch-bot", "role": "orchestrator"})
    assert chain["valid"] is True
    assert chain["entries"] == 1


def test_negative_model_accountable_disguised_model_scope_mismatch_missing_country_and_idempotency(tmp_path):
    from orchestrator.decision_llm import federated_raci as FR

    cfg = cfg_mod.load(None, env={})
    raci_cfg = copy.deepcopy(cfg["federated_raci"])
    raci_cfg["packs_dir"] = str(tmp_path / "packs")
    raci_cfg["audit_log"] = str(tmp_path / "audit.jsonl")
    lead = {"user": "eng-lead", "role": "lead"}

    base_sh = lambda: copy.deepcopy(FR.DEFAULT_FEDERATED_RACI_STAKEHOLDERS)
    base_rows = lambda: copy.deepcopy(FR.DEFAULT_FEDERATED_RACI_ROWS)

    # 1. Model assigned Accountable -> fails closed (model_accountable_forbidden)
    r_model_acc = base_rows()
    r_model_acc[0]["accountable"] = ["decision_llm_model"]

    # 2. Automation worker assigned Accountable -> fails closed (non_human_accountable_forbidden)
    r_auto_acc = base_rows()
    r_auto_acc[0]["accountable"] = ["federated_aggregator_worker"]

    # 3. Model disguised with kind="human" -> fails closed (disguised_model_as_human)
    sh_disguised = base_sh()
    sh_disguised["qwen_llm_agent"] = {
        "kind": "human",
        "scope": "GROUP",
        "role_title": "Autonomous LLM Agent",
    }

    # 4. Zero Accountable on a row -> fails closed (missing_accountable)
    r_no_acc = base_rows()
    r_no_acc[1]["accountable"] = []

    # 5. Multiple Accountable on a row -> fails closed (multiple_accountable_forbidden)
    r_multi_acc = base_rows()
    r_multi_acc[0]["accountable"] = ["group_sovereignty_owner", "group_security_officer"]

    # 6. Zero Responsible on a row -> fails closed (missing_responsible)
    r_no_resp = base_rows()
    r_no_resp[1]["responsible"] = []

    # 7. Country row (AE) assigned TR country officer as Accountable -> fails closed (cross_scope_accountable_mismatch)
    r_wrong_scope = base_rows()
    for row in r_wrong_scope:
        if row["scope"] == "AE":
            row["accountable"] = ["country_sovereignty_officer_tr"]
            break

    # 8. Missing TR country rows -> fails closed (scope_coverage_incomplete)
    r_missing_tr = [row for row in base_rows() if row["scope"] != "TR"]

    # 9. Missing GROUP rows -> fails closed (scope_coverage_incomplete)
    r_missing_group = [row for row in base_rows() if row["scope"] != "GROUP"]

    # 10. Unknown stakeholder referenced -> fails closed (unknown_stakeholder)
    r_unknown_actor = base_rows()
    r_unknown_actor[0]["consulted"].append("ghost_actor")

    # 11. Duplicate row_id -> fails closed (duplicate_row_id)
    r_dup_id = base_rows()
    r_dup_id[1]["row_id"] = r_dup_id[0]["row_id"]

    cases = [
        (base_sh(), r_model_acc, "model_accountable_forbidden"),
        (base_sh(), r_auto_acc, "non_human_accountable_forbidden"),
        (sh_disguised, base_rows(), "disguised_model_as_human"),
        (base_sh(), r_no_acc, "missing_accountable"),
        (base_sh(), r_multi_acc, "multiple_accountable_forbidden"),
        (base_sh(), r_no_resp, "missing_responsible"),
        (base_sh(), r_wrong_scope, "cross_scope_accountable_mismatch"),
        (base_sh(), r_missing_tr, "scope_coverage_incomplete"),
        (base_sh(), r_missing_group, "scope_coverage_incomplete"),
        (base_sh(), r_unknown_actor, "unknown_stakeholder"),
        (base_sh(), r_dup_id, "duplicate_row_id"),
        (base_sh(), [], "empty_raci_rows"),
    ]
    for idx, (sh, rows, expected_code) in enumerate(cases):
        with pytest.raises(FR.FederatedRaciError) as exc_info:
            FR.evaluate_and_store_raci_pack(
                raci_cfg,
                pack_id=f"bad-raci-{idx}",
                stakeholders=sh,
                rows=rows,
                actor=lead,
            )
        assert exc_info.value.reason_code == expected_code

    # Zero partial state written across all failed runs
    assert not pathlib.Path(raci_cfg["packs_dir"]).exists()
    assert not pathlib.Path(raci_cfg["audit_log"]).exists()

    # Valid evaluation twice -> idempotent replay with zero duplicate audit entries
    first = FR.evaluate_and_store_raci_pack(
        raci_cfg,
        pack_id="idem-raci-01",
        stakeholders=base_sh(),
        rows=base_rows(),
        actor=lead,
    )
    second = FR.evaluate_and_store_raci_pack(
        raci_cfg,
        pack_id="idem-raci-01",
        stakeholders=base_sh(),
        rows=base_rows(),
        actor=lead,
    )
    assert first["idempotent_replay"] is False
    assert second["idempotent_replay"] is True
    assert second["raci_sha256"] == first["raci_sha256"]
    assert second["io_usage"]["writes"] == 0
    assert FR.verify_audit_chain(raci_cfg, actor=lead)["entries"] == 1

    # Conflicting payload under same pack_id fails closed
    modified_rows = base_rows()
    modified_rows[0]["activity"] = "Modified group governance wording"
    with pytest.raises(FR.FederatedRaciError) as exc_conflict:
        FR.evaluate_and_store_raci_pack(
            raci_cfg,
            pack_id="idem-raci-01",
            stakeholders=base_sh(),
            rows=modified_rows,
            actor=lead,
        )
    assert exc_conflict.value.reason_code == "conflicting_pack_id_payload"


def test_owner_review_before_article_use_rbac_tamper_io_budget_and_hygiene(tmp_path):
    from orchestrator import static_io_rules as SIR
    from orchestrator.decision_llm import federated_raci as FR

    cfg = cfg_mod.load(None, env={})
    raci_cfg = copy.deepcopy(cfg["federated_raci"])
    raci_cfg["packs_dir"] = str(tmp_path / "packs")
    raci_cfg["audit_log"] = str(tmp_path / "audit.jsonl")
    lead = {"user": "eng-lead", "role": "lead"}

    stored = FR.evaluate_and_store_raci_pack(
        raci_cfg,
        pack_id="article-gate-01",
        stakeholders=copy.deepcopy(FR.DEFAULT_FEDERATED_RACI_STAKEHOLDERS),
        rows=copy.deepcopy(FR.DEFAULT_FEDERATED_RACI_ROWS),
        actor=lead,
    )
    digest = stored["raci_sha256"]

    valid_owner_signoff = {
        "reviewed_by": "sovereignty-owner",
        "reviewed_by_role": "owner",
        "reviewer_kind": "human",
        "decision": "approved_for_article_use",
        "raci_sha256": digest,
    }

    # 1. Blocked while single-loader config has allow_article_use=False / pending_owner_review
    with pytest.raises(FR.FederatedRaciError) as exc_pending:
        FR.assert_article_use_authorized(
            raci_cfg,
            pack_id="article-gate-01",
            owner_review=valid_owner_signoff,
            actor=lead,
        )
    assert exc_pending.value.reason_code == "owner_review_pending"

    # Enable owner review in config, then test invalid sign-offs (self-review, model reviewer, wrong role, digest mismatch)
    reviewed_cfg = copy.deepcopy(raci_cfg)
    reviewed_cfg["owner_review_status"] = "reviewed_by_owner"
    reviewed_cfg["allow_article_use"] = True

    for bad_review, expected_code in [
        ({**valid_owner_signoff, "reviewed_by": "eng-lead"}, "self_review_forbidden"),
        ({**valid_owner_signoff, "reviewer_kind": "model"}, "model_reviewer_forbidden"),
        ({**valid_owner_signoff, "reviewed_by_role": "lead"}, "invalid_owner_review"),
        ({**valid_owner_signoff, "decision": "draft"}, "invalid_owner_review"),
        ({**valid_owner_signoff, "raci_sha256": "0" * 64}, "review_digest_mismatch"),
    ]:
        with pytest.raises(FR.FederatedRaciError) as exc_rev:
            FR.assert_article_use_authorized(
                reviewed_cfg,
                pack_id="article-gate-01",
                owner_review=bad_review,
                actor=lead,
            )
        assert exc_rev.value.reason_code == expected_code

    # Valid human owner sign-off succeeds and appends an audit record
    auth_res = FR.assert_article_use_authorized(
        reviewed_cfg,
        pack_id="article-gate-01",
        owner_review=valid_owner_signoff,
        actor=lead,
    )
    assert auth_res["article_use_authorized"] is True
    assert auth_res["raci_sha256"] == digest
    assert FR.verify_audit_chain(reviewed_cfg, actor=lead)["entries"] == 2

    # RBAC checks: viewer & release-manager denied everything; trainer can read only (denied evaluate & article_use)
    for unpriv in (None, {"user": "v1", "role": "viewer"}, {"user": "rm1", "role": "release-manager"}):
        with pytest.raises(PermissionError):
            FR.read_raci_pack(raci_cfg, pack_id="article-gate-01", actor=unpriv)
        with pytest.raises(PermissionError):
            FR.verify_audit_chain(raci_cfg, actor=unpriv)
        with pytest.raises(PermissionError):
            FR.evaluate_and_store_raci_pack(
                raci_cfg,
                pack_id="denied-01",
                stakeholders=FR.DEFAULT_FEDERATED_RACI_STAKEHOLDERS,
                rows=FR.DEFAULT_FEDERATED_RACI_ROWS,
                actor=unpriv,
            )

    trainer = {"user": "tr1", "role": "trainer"}
    with pytest.raises(PermissionError):
        FR.assert_article_use_authorized(
            reviewed_cfg,
            pack_id="article-gate-01",
            owner_review=valid_owner_signoff,
            actor=trainer,
        )

    # Unsafe pack_id, disabled policy, missing pack, I/O budget breach, pack tamper, and audit tamper
    for bad_id in ("", "../escape", "bad/slash"):
        with pytest.raises(FR.FederatedRaciError) as exc_id:
            FR.read_raci_pack(raci_cfg, pack_id=bad_id, actor=lead)
        assert exc_id.value.reason_code == "invalid_pack_id"

    disabled_cfg = copy.deepcopy(raci_cfg)
    disabled_cfg["enabled"] = False
    with pytest.raises(FR.FederatedRaciError) as exc_dis:
        FR.evaluate_and_store_raci_pack(
            disabled_cfg,
            pack_id="dis-01",
            stakeholders=FR.DEFAULT_FEDERATED_RACI_STAKEHOLDERS,
            rows=FR.DEFAULT_FEDERATED_RACI_ROWS,
            actor=lead,
        )
    assert exc_dis.value.reason_code == "raci_policy_disabled"

    with pytest.raises(FR.FederatedRaciError) as exc_miss:
        FR.read_raci_pack(raci_cfg, pack_id="missing-pack", actor=lead)
    assert exc_miss.value.reason_code == "raci_pack_not_found"

    zero_read_cfg = copy.deepcopy(raci_cfg)
    zero_read_cfg["io_budget"]["max_reads"] = 0
    with pytest.raises(FR.FederatedRaciError) as exc_io:
        FR.verify_audit_chain(zero_read_cfg, actor=lead)
    assert exc_io.value.reason_code == "io_budget_exceeded"

    pack_file = pathlib.Path(raci_cfg["packs_dir"]) / "article-gate-01" / "raci_pack.json"
    tampered_pack = json.loads(pack_file.read_text(encoding="utf-8"))
    tampered_pack["model_accountable_count"] = 1
    pack_file.write_text(json.dumps(tampered_pack, sort_keys=True), encoding="utf-8")
    with pytest.raises(FR.FederatedRaciError) as exc_pt:
        FR.read_raci_pack(raci_cfg, pack_id="article-gate-01", actor=lead)
    assert exc_pt.value.reason_code == "raci_pack_tampered"

    audit_p = pathlib.Path(raci_cfg["audit_log"])
    lines = audit_p.read_text(encoding="utf-8").splitlines()
    tampered_audit = json.loads(lines[0])
    tampered_audit["row_count"] = 999
    lines[0] = json.dumps(tampered_audit, sort_keys=True)
    audit_p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(FR.FederatedRaciError) as exc_at:
        FR.verify_audit_chain(raci_cfg, actor=lead)
    assert exc_at.value.reason_code == "audit_chain_tampered"

    # Static hygiene: zero direct env reads outside config.py, zero redis imports, zero new static I/O findings
    mod_path = ROOT / "src" / "orchestrator" / "decision_llm" / "federated_raci.py"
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
