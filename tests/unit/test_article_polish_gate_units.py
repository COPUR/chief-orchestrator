"""Red-first TDD unit and journey tests for ORCH-48 ([DM-SOV 14/14]):
Article polish follow-ups: public article consistency verifier, date/time and
unproven-done claim guard, and stop-order publication gate.

Trace: ORCH-48 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-48
Gherkin: features/backlog/orch_48.feature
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
FEATURE_PATH = ROOT / "features" / "backlog" / "orch_48.feature"
POLISH_DOC_PATH = ROOT / "docs" / "adoption" / "dm-sov-14-article-polish-followups.md"


def test_orch_48_gherkin_feature_parses_with_traceability():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/orch_48.feature missing"
    raw_text = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw_text)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@ORCH-48", "@UC-ORCH-BACKLOG", "@ORCH-FS-BACKLOG", "@ORCH-F-48"} <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw_text
    assert "handles that input" not in raw_text


def test_single_loader_article_polish_gate_defaults_env_and_fail_closed_validation(tmp_path):
    cfg = cfg_mod.load(None, env={})
    ap = cfg["article_polish_gate"]
    assert ap["enabled"] is True
    assert ap["forbid_dates_and_times"] is True
    assert ap["forbid_unproven_done_claims"] is True
    assert ap["require_bidirectional_companion_links"] is True
    assert ap["publication_stop_order_active"] is True
    assert ap["allow_live_publication"] is False
    assert ap["allow_chief_dispatch"] is False
    assert ap["max_caption_words"] == 25
    assert ap["max_caption_chars"] == 180
    assert ap["min_key_takeaways"] == 3
    assert ap["polish_doc"].endswith("docs/adoption/dm-sov-14-article-polish-followups.md")
    assert ap["reports_dir"].endswith("var/decision-llm/article-polish-reports")
    assert ap["audit_log"].endswith("var/decision-llm/article-polish-audit.jsonl")
    assert ap["io_budget"]["max_network_calls"] == 0

    custom_reports = tmp_path / "polish-reports"
    custom_audit = tmp_path / "polish-audit.jsonl"
    cfg_env = cfg_mod.load(
        None,
        env={
            "CHIEF_ARTICLE_POLISH_REPORTS_DIR": str(custom_reports),
            "CHIEF_ARTICLE_POLISH_AUDIT_LOG": str(custom_audit),
            "CHIEF_ARTICLE_POLISH_STOP_ORDER_ACTIVE": "false",
            "CHIEF_ARTICLE_POLISH_ALLOW_LIVE_PUBLICATION": "true",
            "CHIEF_ARTICLE_POLISH_ALLOW_CHIEF_DISPATCH": "true",
        },
    )
    assert cfg_env["article_polish_gate"]["reports_dir"] == str(custom_reports)
    assert cfg_env["article_polish_gate"]["audit_log"] == str(custom_audit)
    assert cfg_env["article_polish_gate"]["publication_stop_order_active"] is False
    assert cfg_env["article_polish_gate"]["allow_live_publication"] is True
    assert cfg_env["article_polish_gate"]["allow_chief_dispatch"] is True

    for bad_env in (
        {"CHIEF_ARTICLE_POLISH_STOP_ORDER_ACTIVE": "maybe"},
        {"CHIEF_ARTICLE_POLISH_ALLOW_LIVE_PUBLICATION": "maybe"},
        {"CHIEF_ARTICLE_POLISH_ALLOW_CHIEF_DISPATCH": "maybe"},
        {"CHIEF_ARTICLE_POLISH_ALLOW_LIVE_PUBLICATION": "true"},
        {"CHIEF_ARTICLE_POLISH_ALLOW_CHIEF_DISPATCH": "true"},
    ):
        with pytest.raises(cfg_mod.ConfigError):
            cfg_mod.load(None, env=bad_env)

    invalid_patches = [
        ({"article_polish_gate": {"enabled": False}}, "article_polish_gate.enabled"),
        ({"article_polish_gate": {"forbid_dates_and_times": False}}, "forbid_dates_and_times"),
        ({"article_polish_gate": {"forbid_unproven_done_claims": False}}, "forbid_unproven_done_claims"),
        ({"article_polish_gate": {"require_bidirectional_companion_links": False}}, "require_bidirectional_companion_links"),
        ({"article_polish_gate": {"allow_live_publication": True}}, "allow_live_publication"),
        ({"article_polish_gate": {"allow_chief_dispatch": True}}, "allow_chief_dispatch"),
        ({"article_polish_gate": {"max_caption_words": 0}}, "max_caption_words"),
        ({"article_polish_gate": {"max_caption_chars": 10}}, "max_caption_chars"),
        ({"article_polish_gate": {"min_key_takeaways": 0}}, "min_key_takeaways"),
        ({"article_polish_gate": {"polish_doc": ""}}, "polish_doc"),
        ({"article_polish_gate": {"reports_dir": "  "}}, "reports_dir"),
        ({"article_polish_gate": {"audit_log": ""}}, "audit_log"),
        ({"article_polish_gate": {"io_budget": {"max_reads": 0}}}, "max_reads"),
        ({"article_polish_gate": {"io_budget": {"max_network_calls": 1}}}, "max_network_calls"),
    ]
    for patch, match in invalid_patches:
        bad = tmp_path / f"bad-{hashlib.sha1(json.dumps(patch, sort_keys=True).encode()).hexdigest()[:8]}.yaml"
        bad.write_text(yaml.safe_dump(patch), encoding="utf-8")
        with pytest.raises(cfg_mod.ConfigError, match=match):
            cfg_mod.load(path=bad, env={})


def test_temporal_journey_verifies_canonical_article_pair_and_committed_polish_doc(tmp_path):
    from orchestrator.decision_llm import article_polish_gate as APG

    assert POLISH_DOC_PATH.is_file(), "Committed DM-SOV 14/14 article polish follow-up doc missing"
    doc_md = POLISH_DOC_PATH.read_text(encoding="utf-8")
    for token in (
        "ORCH-48",
        "DM-SOV 14/14",
        "DEBT-ORCH-CD7307AC",
        "DEBT-ORCH-36A6BA22",
        "DEBT-ORCH-4694F7D6",
        "Key takeaways",
        "companion",
        "stop order",
    ):
        assert token in doc_md

    cfg = cfg_mod.load(
        None,
        env={
            "CHIEF_ARTICLE_POLISH_REPORTS_DIR": str(tmp_path / "reports"),
            "CHIEF_ARTICLE_POLISH_AUDIT_LOG": str(tmp_path / "audit.jsonl"),
        },
    )
    ap_cfg = cfg["article_polish_gate"]
    actor = {"user": "chief-plt", "role": "orchestrator"}

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            tq = f"orch48-test-{uuid.uuid4().hex[:8]}"
            with ThreadPoolExecutor(max_workers=2) as pool:
                async with Worker(
                    env.client,
                    task_queue=tq,
                    workflows=[APG.ArticlePolishAuditWorkflow],
                    activities=[APG.verify_article_polish_activity],
                    activity_executor=pool,
                ):
                    return await env.client.execute_workflow(
                        APG.ArticlePolishAuditWorkflow.run,
                        {
                            "ap_cfg": ap_cfg,
                            "audit_id": "dm-sov-14-public-polish-check",
                            "article_pair": copy.deepcopy(APG.CANONICAL_PUBLIC_ARTICLE_PAIR),
                            "actor": actor,
                        },
                        id=f"orch48-wf-{uuid.uuid4().hex[:8]}",
                        task_queue=tq,
                    )

    res = asyncio.run(_run())
    assert res["status"] == "verified_polish_consistent"
    assert res["idempotent_replay"] is False
    assert res["article_count"] == 2
    assert res["publication_stop_order_active"] is True
    assert res["live_publication_authorized"] is False
    assert res["chief_dispatch_authorized"] is False
    assert len(res["polish_sha256"]) == 64
    assert res["io_usage"]["network_calls"] == 0

    stored = APG.read_polish_report(
        ap_cfg,
        audit_id="dm-sov-14-public-polish-check",
        actor={"user": "trainer-1", "role": "trainer"},
    )
    assert stored["polish_sha256"] == res["polish_sha256"]
    assert stored["articles_checked"] == [
        "decision-layer-model-architecture",
        "decision-model-data-sovereignty-federated-target",
    ]
    assert stored["checks"]["dates_and_times_absent"] is True
    assert stored["checks"]["unproven_done_claims_absent"] is True
    assert stored["checks"]["bidirectional_companion_links_valid"] is True
    assert stored["checks"]["figure_numbering_contiguous"] is True
    assert stored["checks"]["captions_within_cap"] is True
    assert stored["checks"]["key_takeaways_complete"] is True
    assert stored["checks"]["terminology_consistent"] is True

    chain = APG.verify_audit_chain(ap_cfg, actor=actor)
    assert chain["valid"] is True
    assert chain["entries"] == 1


def test_negative_dates_clock_times_unproven_claims_figures_captions_links_terms_and_idempotency(tmp_path):
    from orchestrator.decision_llm import article_polish_gate as APG

    cfg = cfg_mod.load(
        None,
        env={
            "CHIEF_ARTICLE_POLISH_REPORTS_DIR": str(tmp_path / "reports"),
            "CHIEF_ARTICLE_POLISH_AUDIT_LOG": str(tmp_path / "audit.jsonl"),
        },
    )
    ap_cfg = cfg["article_polish_gate"]
    actor = {"user": "chief-plt", "role": "orchestrator"}

    # 1. Missing / wrong article count
    with pytest.raises(APG.ArticlePolishError) as exc:
        APG.verify_and_store_polish_report(
            ap_cfg,
            audit_id="bad-count",
            article_pair={"articles": [copy.deepcopy(APG.CANONICAL_PUBLIC_ARTICLE_PAIR["articles"][0])]},
            actor=actor,
        )
    assert exc.value.code == "invalid_article_pair"

    # 2. ISO date, natural-language date, and clock time all fail closed
    for idx, forbidden_snippet in enumerate(
        (
            "Updated on 2026-12-16 for publication.",
            "Reviewed on 16 Dec 2026 after target additions.",
            "Checked on December 16, 2026 afternoon.",
            "Published at 14:30 UTC after review.",
            "Verified at 3:45 pm local time.",
        )
    ):
        bad_pair = copy.deepcopy(APG.CANONICAL_PUBLIC_ARTICLE_PAIR)
        bad_pair["articles"][0]["body"] += " " + forbidden_snippet
        with pytest.raises(APG.ArticlePolishError) as exc:
            APG.verify_and_store_polish_report(
                ap_cfg, audit_id=f"bad-dt-{idx}", article_pair=bad_pair, actor=actor
            )
        assert exc.value.code == "date_or_clock_time_forbidden"

    # 3. Unproven control stated as done/live in production
    for idx, unproven in enumerate(
        (
            "Two-country federated training is live in production today.",
            "Cross-border FedAvg aggregation is currently running in production.",
            "Active-active synchronous replication control is already completed and verified in production.",
        )
    ):
        bad_pair = copy.deepcopy(APG.CANONICAL_PUBLIC_ARTICLE_PAIR)
        bad_pair["articles"][1]["key_takeaways"][0] = unproven
        with pytest.raises(APG.ArticlePolishError) as exc:
            APG.verify_and_store_polish_report(
                ap_cfg, audit_id=f"bad-claim-{idx}", article_pair=bad_pair, actor=actor
            )
        assert exc.value.code == "unproven_control_claimed_done"

    # 4. Non-contiguous figure numbering
    bad_fig_gap = copy.deepcopy(APG.CANONICAL_PUBLIC_ARTICLE_PAIR)
    bad_fig_gap["articles"][0]["figures"][1]["number"] = 3
    with pytest.raises(APG.ArticlePolishError) as exc:
        APG.verify_and_store_polish_report(
            ap_cfg, audit_id="bad-fig-gap", article_pair=bad_fig_gap, actor=actor
        )
    assert exc.value.code == "figure_numbering_non_contiguous"

    # 5. Orphaned figure reference in body
    bad_fig_ref = copy.deepcopy(APG.CANONICAL_PUBLIC_ARTICLE_PAIR)
    bad_fig_ref["articles"][0]["body"] += " See Figure 9 for details."
    with pytest.raises(APG.ArticlePolishError) as exc:
        APG.verify_and_store_polish_report(
            ap_cfg, audit_id="bad-fig-ref", article_pair=bad_fig_ref, actor=actor
        )
    assert exc.value.code == "dangling_figure_reference"

    # 6. Oversized caption (> 25 words)
    bad_caption = copy.deepcopy(APG.CANONICAL_PUBLIC_ARTICLE_PAIR)
    bad_caption["articles"][0]["figures"][0]["caption"] = " ".join(["word"] * 28)
    with pytest.raises(APG.ArticlePolishError) as exc:
        APG.verify_and_store_polish_report(
            ap_cfg, audit_id="bad-caption", article_pair=bad_caption, actor=actor
        )
    assert exc.value.code == "caption_exceeds_limit"

    # 7. Broken or missing bidirectional companion link
    bad_link = copy.deepcopy(APG.CANONICAL_PUBLIC_ARTICLE_PAIR)
    bad_link["articles"][0]["companion_links"] = ["https://example.invalid/wrong-slug"]
    with pytest.raises(APG.ArticlePolishError) as exc:
        APG.verify_and_store_polish_report(
            ap_cfg, audit_id="bad-link", article_pair=bad_link, actor=actor
        )
    assert exc.value.code == "companion_link_mismatch"

    # 8. Missing Key takeaways (< min_key_takeaways)
    bad_takeaways = copy.deepcopy(APG.CANONICAL_PUBLIC_ARTICLE_PAIR)
    bad_takeaways["articles"][1]["key_takeaways"] = ["Only one takeaway."]
    with pytest.raises(APG.ArticlePolishError) as exc:
        APG.verify_and_store_polish_report(
            ap_cfg, audit_id="bad-takeaways", article_pair=bad_takeaways, actor=actor
        )
    assert exc.value.code == "key_takeaways_incomplete"

    # 9. Terminology drift / forbidden synonym
    bad_term = copy.deepcopy(APG.CANONICAL_PUBLIC_ARTICLE_PAIR)
    bad_term["articles"][1]["body"] += " The model is Accountable for approvals."
    with pytest.raises(APG.ArticlePolishError) as exc:
        APG.verify_and_store_polish_report(
            ap_cfg, audit_id="bad-term", article_pair=bad_term, actor=actor
        )
    assert exc.value.code == "terminology_inconsistency"

    # 10. Invalid audit_id
    with pytest.raises(APG.ArticlePolishError) as exc:
        APG.verify_and_store_polish_report(
            ap_cfg,
            audit_id="../escape",
            article_pair=copy.deepcopy(APG.CANONICAL_PUBLIC_ARTICLE_PAIR),
            actor=actor,
        )
    assert exc.value.code == "invalid_audit_id"

    # 11. Idempotent replay vs conflict on same audit_id
    first = APG.verify_and_store_polish_report(
        ap_cfg,
        audit_id="idem-polish-01",
        article_pair=copy.deepcopy(APG.CANONICAL_PUBLIC_ARTICLE_PAIR),
        actor=actor,
    )
    replay = APG.verify_and_store_polish_report(
        ap_cfg,
        audit_id="idem-polish-01",
        article_pair=copy.deepcopy(APG.CANONICAL_PUBLIC_ARTICLE_PAIR),
        actor=actor,
    )
    assert replay["idempotent_replay"] is True
    assert replay["polish_sha256"] == first["polish_sha256"]
    assert APG.verify_audit_chain(ap_cfg, actor=actor)["entries"] == 1

    mutated = copy.deepcopy(APG.CANONICAL_PUBLIC_ARTICLE_PAIR)
    mutated["articles"][0]["key_takeaways"][0] = "Additional consistent takeaway covering in-country raw-data residency."
    with pytest.raises(APG.ArticlePolishError) as exc:
        APG.verify_and_store_polish_report(
            ap_cfg, audit_id="idem-polish-01", article_pair=mutated, actor=actor
        )
    assert exc.value.code == "audit_id_conflict"


def test_stop_order_publication_gate_rbac_tamper_detection_io_budget_and_hygiene(tmp_path):
    from orchestrator.decision_llm import article_polish_gate as APG
    from orchestrator.decision_llm import rbac

    cfg = cfg_mod.load(
        None,
        env={
            "CHIEF_ARTICLE_POLISH_REPORTS_DIR": str(tmp_path / "reports"),
            "CHIEF_ARTICLE_POLISH_AUDIT_LOG": str(tmp_path / "audit.jsonl"),
        },
    )
    ap_cfg = cfg["article_polish_gate"]
    lead = {"user": "eng-lead", "role": "lead"}
    orch = {"user": "chief-plt", "role": "orchestrator"}
    viewer = {"user": "auditor", "role": "viewer"}

    # RBAC checks
    assert auth.can("lead", "article.polish.verify") is True
    assert auth.can("lead", "article.polish.read") is True
    assert auth.can("lead", "article.polish.publish_authorize") is True
    assert auth.can("orchestrator", "article.polish.verify") is True
    assert auth.can("orchestrator", "article.polish.read") is True
    assert auth.can("orchestrator", "article.polish.publish_authorize") is False
    assert auth.can("trainer", "article.polish.read") is True
    assert auth.can("trainer", "article.polish.verify") is False
    assert auth.can("viewer", "article.polish.read") is False

    with pytest.raises(rbac.RBACDenied):
        APG.verify_and_store_polish_report(
            ap_cfg,
            audit_id="rbac-deny",
            article_pair=copy.deepcopy(APG.CANONICAL_PUBLIC_ARTICLE_PAIR),
            actor=viewer,
        )
    with pytest.raises(rbac.RBACDenied):
        APG.assert_live_publication_authorized(
            ap_cfg, audit_id="rbac-deny", owner_lift_approval={}, actor=orch
        )

    stored = APG.verify_and_store_polish_report(
        ap_cfg,
        audit_id="stop-order-polish",
        article_pair=copy.deepcopy(APG.CANONICAL_PUBLIC_ARTICLE_PAIR),
        actor=lead,
    )

    # Stop-order default blocks live publication and chief dispatch fail-closed
    with pytest.raises(APG.ArticlePolishError) as exc:
        APG.assert_live_publication_authorized(
            ap_cfg,
            audit_id="stop-order-polish",
            owner_lift_approval={
                "approved_by": "group-owner",
                "approved_by_role": "owner",
                "approver_kind": "human",
                "decision": "lift_stop_order_for_article_publication",
                "polish_sha256": stored["polish_sha256"],
            },
            actor=lead,
        )
    assert exc.value.code == "stop_order_hold_active"

    # Once stop order is explicitly lifted in config, four-eyes human owner approval checks enforce strict rules
    lifted_cfg = copy.deepcopy(ap_cfg)
    lifted_cfg["publication_stop_order_active"] = False
    lifted_cfg["allow_live_publication"] = True
    lifted_cfg["allow_chief_dispatch"] = True

    for bad_approval, expected_code in (
        (
            {
                "approved_by": "qwen-model",
                "approved_by_role": "owner",
                "approver_kind": "model",
                "decision": "lift_stop_order_for_article_publication",
                "polish_sha256": stored["polish_sha256"],
            },
            "model_approver_forbidden",
        ),
        (
            {
                "approved_by": "eng-lead",
                "approved_by_role": "owner",
                "approver_kind": "human",
                "decision": "lift_stop_order_for_article_publication",
                "polish_sha256": stored["polish_sha256"],
            },
            "self_approval_forbidden",
        ),
        (
            {
                "approved_by": "group-owner",
                "approved_by_role": "lead",
                "approver_kind": "human",
                "decision": "wrong",
                "polish_sha256": stored["polish_sha256"],
            },
            "invalid_owner_lift_approval",
        ),
        (
            {
                "approved_by": "group-owner",
                "approved_by_role": "owner",
                "approver_kind": "human",
                "decision": "lift_stop_order_for_article_publication",
                "polish_sha256": "0" * 64,
            },
            "approval_digest_mismatch",
        ),
    ):
        with pytest.raises(APG.ArticlePolishError) as exc:
            APG.assert_live_publication_authorized(
                lifted_cfg,
                audit_id="stop-order-polish",
                owner_lift_approval=bad_approval,
                actor=lead,
            )
        assert exc.value.code == expected_code

    auth_res = APG.assert_live_publication_authorized(
        lifted_cfg,
        audit_id="stop-order-polish",
        owner_lift_approval={
            "approved_by": "group-owner",
            "approved_by_role": "owner",
            "approver_kind": "human",
            "decision": "lift_stop_order_for_article_publication",
            "polish_sha256": stored["polish_sha256"],
        },
        actor=lead,
    )
    assert auth_res["live_publication_authorized"] is True
    assert auth_res["chief_dispatch_authorized"] is True

    # Tampering detection on stored polish report and audit chain
    report_file = tmp_path / "reports" / "stop-order-polish.json"
    tampered = json.loads(report_file.read_text(encoding="utf-8"))
    tampered["article_count"] = 99
    report_file.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(APG.ArticlePolishError) as exc:
        APG.read_polish_report(ap_cfg, audit_id="stop-order-polish", actor=lead)
    assert exc.value.code == "report_tampered"

    with pytest.raises(APG.ArticlePolishError) as exc:
        APG.read_polish_report(ap_cfg, audit_id="does-not-exist", actor=lead)
    assert exc.value.code == "report_not_found"

    audit_file = tmp_path / "audit.jsonl"
    raw_audit = audit_file.read_text(encoding="utf-8")
    audit_file.write_text(raw_audit.replace("stop-order-polish", "tampered-id", 1), encoding="utf-8")
    with pytest.raises(APG.ArticlePolishError) as exc:
        APG.verify_audit_chain(ap_cfg, actor=lead)
    assert exc.value.code == "audit_chain_tampered"

    # I/O budget fail-closed
    tight_cfg = copy.deepcopy(ap_cfg)
    tight_cfg["io_budget"]["max_writes"] = 0
    with pytest.raises(APG.ArticlePolishError) as exc:
        APG.verify_and_store_polish_report(
            tight_cfg,
            audit_id="budget-exceeded",
            article_pair=copy.deepcopy(APG.CANONICAL_PUBLIC_ARTICLE_PAIR),
            actor=lead,
        )
    assert exc.value.code == "io_budget_exceeded"

    # Static hygiene: module reads zero os.environ directly and makes zero network imports
    mod_src = (ROOT / "src" / "orchestrator" / "decision_llm" / "article_polish_gate.py").read_text(encoding="utf-8")
    tree = ast.parse(mod_src)
    assert "os.environ" not in mod_src
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in {"requests", "httpx", "urllib", "socket"}
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in {"requests", "httpx", "urllib", "socket"}
