"""Red-first TDD unit and Temporal journey tests for ORCH-47 ([DM-SOV 13/14]):
Diagram follow-ups: as-is / to-be pairs for other technical figures.

Trace: ORCH-47 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-47
Gherkin: features/backlog/orch_47.feature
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
FEATURE_PATH = ROOT / "features" / "backlog" / "orch_47.feature"
STUDY_DOC_PATH = ROOT / "docs" / "adoption" / "dm-sov-13-technical-figure-pairs.md"


def _baseline_as_is_figures() -> list[dict]:
    return [
        {
            "figure_number": 1,
            "slot_key": "system_context",
            "variant": "as_is",
            "title": "Decision-model advisory boundary (as-is)",
            "caption": "Figure 1 (As-Is): Deterministic gates own blocking checks while the decision model provides non-blocking advisory rankings over masked metadata.",
            "lifecycle_state": "active_baseline",
        },
        {
            "figure_number": 2,
            "slot_key": "deployment",
            "variant": "as_is",
            "title": "Local inference and rented training deployment (as-is)",
            "caption": "Figure 2 (As-Is): On-premise orchestrator and local inference runtime paired with ephemeral rented GPU training over pre-masked bundles.",
            "lifecycle_state": "active_baseline",
        },
        {
            "figure_number": 3,
            "slot_key": "data_flow",
            "variant": "as_is",
            "title": "On-premise masking and triple leak scan (as-is)",
            "caption": "Figure 3 (As-Is): Candidate records pass deterministic masking and triple leak scanning locally before any export archive is staged.",
            "lifecycle_state": "active_baseline",
        },
        {
            "figure_number": 4,
            "slot_key": "audit_chain",
            "variant": "as_is",
            "title": "Local append-only AAA audit ledger (as-is)",
            "caption": "Figure 4 (As-Is): Hash-chained local JSONL audit records capture actor, timestamp, and artifact SHA-256 digests under owner retention.",
            "lifecycle_state": "active_baseline",
        },
        {
            "figure_number": 5,
            "slot_key": "training_pipeline",
            "variant": "as_is",
            "title": "Single-partition LoRA SFT/DPO training pipeline (as-is)",
            "caption": "Figure 5 (As-Is): Single-partition SFT and DPO LoRA fine-tuning pipeline producing candidate adapter weights from masked transcripts.",
            "lifecycle_state": "active_baseline",
        },
        {
            "figure_number": 6,
            "slot_key": "promotion_gates",
            "variant": "as_is",
            "title": "Locked evaluation and keep-or-revert gate (as-is)",
            "caption": "Figure 6 (As-Is): Candidate adapters must beat the champion on the locked evaluation set without per-category regression before promotion.",
            "lifecycle_state": "active_baseline",
        },
    ]


def _drafted_to_be_pairs() -> list[dict]:
    return [
        {
            "paired_with_slot": "deployment",
            "source_figure_number": 2,
            "draft_path": "articles/decision-model/v5/pairs/figure-2-deployment-to-be.mmd",
            "variant": "to_be",
            "title": "Two-country active-active sovereign deployment (to-be)",
            "caption": "[Roadmap] Target deployment topology with in-country active-active pairs and zero cross-border raw data replication.",
            "lifecycle_state": "roadmap",
            "roadmap_badge_present": True,
        },
        {
            "paired_with_slot": "training_pipeline",
            "source_figure_number": 5,
            "draft_path": "articles/decision-model/v5/pairs/figure-5-training-pipeline-to-be.mmd",
            "variant": "to_be",
            "title": "In-country LoRA training and federated averaging pipeline (to-be)",
            "caption": "[Roadmap] Target training pipeline running in-country LoRA fine-tuning and signed-manifest federated adapter averaging.",
            "lifecycle_state": "roadmap",
            "roadmap_badge_present": True,
        },
        {
            "paired_with_slot": "promotion_gates",
            "source_figure_number": 6,
            "draft_path": "articles/decision-model/v5/pairs/figure-6-promotion-gates-to-be.mmd",
            "variant": "to_be",
            "title": "Per-country and group dual keep-or-revert promotion gates (to-be)",
            "caption": "[Roadmap] Target promotion gate requiring both country-partition and group locked evaluations plus human Accountable sign-off.",
            "lifecycle_state": "roadmap",
            "roadmap_badge_present": True,
        },
    ]


def test_orch_47_gherkin_feature_parses_with_traceability():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/orch_47.feature missing"
    raw_text = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw_text)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@ORCH-47", "@UC-ORCH-BACKLOG", "@ORCH-FS-BACKLOG", "@ORCH-F-47"} <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 5
    assert "is implemented as described" not in raw_text
    assert "handles that input" not in raw_text


def test_single_loader_technical_figure_pairs_defaults_env_and_fail_closed_validation(tmp_path):
    cfg = cfg_mod.load(None, env={})
    tfp = cfg["technical_figure_pairs"]
    assert tfp["enabled"] is True
    assert tfp["default_decision"] == "retain_as_is_only"
    assert tfp["owner_approved_publication"] is False
    assert tfp["max_caption_chars"] == 250
    assert tfp["require_roadmap_marker_on_to_be"] is True
    assert tfp["required_figure_topics"] == ["deployment", "training_pipeline", "promotion_gates"]
    assert tfp["study_doc"].endswith("docs/adoption/dm-sov-13-technical-figure-pairs.md")
    assert tfp["records_dir"].endswith("var/decision-llm/technical-figure-pairs")
    assert tfp["audit_log"].endswith("var/decision-llm/technical-figure-pairs-audit.jsonl")
    assert tfp["io_budget"]["max_network_calls"] == 0

    custom_dir = tmp_path / "fig-records"
    custom_audit = tmp_path / "fig-audit.jsonl"
    cfg_env = cfg_mod.load(
        None,
        env={
            "CHIEF_TECH_FIGURES_RECORDS_DIR": str(custom_dir),
            "CHIEF_TECH_FIGURES_AUDIT_LOG": str(custom_audit),
            "CHIEF_TECH_FIGURES_MAX_CAPTION_CHARS": "240",
            "CHIEF_TECH_FIGURES_OWNER_APPROVED": "true",
            "CHIEF_TECH_FIGURES_DEFAULT_DECISION": "publish_as_is_to_be_pairs",
        },
    )
    assert cfg_env["technical_figure_pairs"]["records_dir"] == str(custom_dir)
    assert cfg_env["technical_figure_pairs"]["audit_log"] == str(custom_audit)
    assert cfg_env["technical_figure_pairs"]["max_caption_chars"] == 240
    assert cfg_env["technical_figure_pairs"]["owner_approved_publication"] is True
    assert cfg_env["technical_figure_pairs"]["default_decision"] == "publish_as_is_to_be_pairs"

    for bad_env in (
        {"CHIEF_TECH_FIGURES_OWNER_APPROVED": "not-a-bool"},
        {"CHIEF_TECH_FIGURES_MAX_CAPTION_CHARS": "abc"},
        {"CHIEF_TECH_FIGURES_DEFAULT_DECISION": "publish_as_is_to_be_pairs"},
    ):
        with pytest.raises(cfg_mod.ConfigError):
            cfg_mod.load(None, env=bad_env)

    invalid_patches = [
        ({"technical_figure_pairs": {"enabled": False}}, "technical_figure_pairs.enabled"),
        ({"technical_figure_pairs": {"default_decision": "unknown_mode"}}, "default_decision"),
        (
            {
                "technical_figure_pairs": {
                    "default_decision": "publish_as_is_to_be_pairs",
                    "owner_approved_publication": False,
                }
            },
            "owner_approved_publication",
        ),
        ({"technical_figure_pairs": {"max_caption_chars": 251}}, "max_caption_chars"),
        ({"technical_figure_pairs": {"max_caption_chars": 0}}, "max_caption_chars"),
        (
            {"technical_figure_pairs": {"require_roadmap_marker_on_to_be": False}},
            "require_roadmap_marker_on_to_be",
        ),
        ({"technical_figure_pairs": {"required_figure_topics": ["deployment"]}}, "required_figure_topics"),
        ({"technical_figure_pairs": {"records_dir": "  "}}, "records_dir"),
        ({"technical_figure_pairs": {"audit_log": ""}}, "audit_log"),
        ({"technical_figure_pairs": {"study_doc": ""}}, "study_doc"),
        ({"technical_figure_pairs": {"io_budget": {"max_reads": 0}}}, "max_reads"),
        ({"technical_figure_pairs": {"io_budget": {"max_network_calls": 1}}}, "max_network_calls"),
    ]
    for patch, match in invalid_patches:
        bad = tmp_path / f"bad-{hashlib.sha1(json.dumps(patch, sort_keys=True).encode()).hexdigest()[:8]}.yaml"
        bad.write_text(yaml.safe_dump(patch), encoding="utf-8")
        with pytest.raises(cfg_mod.ConfigError, match=match):
            cfg_mod.load(path=bad, env={})


def test_temporal_journey_retains_as_is_by_default_and_publishes_renumbered_pairs_when_approved(tmp_path):
    from orchestrator.decision_llm import technical_figure_pairs as TFP

    assert STUDY_DOC_PATH.is_file(), "Committed DM-SOV 13/14 adoption/decision report missing"
    doc_md = STUDY_DOC_PATH.read_text(encoding="utf-8")
    for token in (
        "ORCH-47",
        "DM-SOV 13/14",
        "technical_figure_pairs",
        "Figure 2",
        "Figure 5",
        "Figure 6",
        "250",
        "roadmap",
        "retain_as_is_only",
        "publish_as_is_to_be_pairs",
    ):
        assert token in doc_md

    cfg = cfg_mod.load(None, env={})
    tfp_cfg = copy.deepcopy(cfg["technical_figure_pairs"])
    tfp_cfg["records_dir"] = str(tmp_path / "records")
    tfp_cfg["audit_log"] = str(tmp_path / "audit.jsonl")
    lead = {"user": "eng-lead", "role": "lead"}

    async def _run_wf(review_id: str, cfg_override: dict, decision: str, rationale: str) -> dict:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            tq = f"tfp-tq-{uuid.uuid4().hex[:8]}"
            with ThreadPoolExecutor(max_workers=2) as pool:
                async with Worker(
                    env.client,
                    task_queue=tq,
                    workflows=[TFP.TechnicalFigurePairsReviewWorkflow],
                    activities=[TFP.review_technical_figure_pairs_activity],
                    activity_executor=pool,
                ):
                    return await env.client.execute_workflow(
                        TFP.TechnicalFigurePairsReviewWorkflow.run,
                        {
                            "tfp_cfg": cfg_override,
                            "review_id": review_id,
                            "decision": decision,
                            "rationale": rationale,
                            "as_is_figures": _baseline_as_is_figures(),
                            "to_be_drafts": _drafted_to_be_pairs(),
                            "actor": lead,
                        },
                        id=f"wf-tfp-{uuid.uuid4().hex[:8]}",
                        task_queue=tq,
                    )

    # Path A: retain_as_is_only preserves 1..6 numbering without churn and marks all 3 drafts reviewed + roadmap
    retained = asyncio.run(
        _run_wf(
            "tfp-retain-20261216",
            tfp_cfg,
            "retain_as_is_only",
            "Retain Figures 1..6 as-is numbering to avoid renumbering churn across companion articles.",
        )
    )
    assert retained["decision"] == "retain_as_is_only"
    assert retained["to_be_applied"] is False
    assert retained["published_figure_count"] == 6
    assert retained["renumbered"] is False
    assert retained["all_to_be_marked_roadmap"] is True
    assert retained["max_caption_length_observed"] <= 250
    assert retained["io_usage"]["network_calls"] == 0

    stored_retain = TFP.read_figure_pairs_record(
        tfp_cfg,
        review_id="tfp-retain-20261216",
        actor={"user": "trainer-reader", "role": "trainer"},
    )
    assert [f["published_number"] for f in stored_retain["published_figures"]] == [1, 2, 3, 4, 5, 6]
    assert len(stored_retain["deferred_to_be_drafts"]) == 3
    assert all(d["applied"] is False and d["lifecycle_state"] == "roadmap" for d in stored_retain["deferred_to_be_drafts"])

    # Path B: owner-approved publish_as_is_to_be_pairs renumbers 1..9 consistently with <=250 captions & roadmap markers
    approved_cfg = copy.deepcopy(tfp_cfg)
    approved_cfg["owner_approved_publication"] = True
    published = asyncio.run(
        _run_wf(
            "tfp-publish-20261216",
            approved_cfg,
            "publish_as_is_to_be_pairs",
            "Owner approved publishing paired as-is / to-be figures for deployment, training pipeline, and promotion gates.",
        )
    )
    assert published["decision"] == "publish_as_is_to_be_pairs"
    assert published["to_be_applied"] is True
    assert published["published_figure_count"] == 9
    assert published["renumbered"] is True
    assert published["all_to_be_marked_roadmap"] is True
    assert published["max_caption_length_observed"] <= 250

    stored_pub = TFP.read_figure_pairs_record(approved_cfg, review_id="tfp-publish-20261216", actor=lead)
    pub_figs = stored_pub["published_figures"]
    assert [f["published_number"] for f in pub_figs] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    # Verify exact pairing order: Fig 2 (deployment as_is) -> Fig 3 (deployment to_be),
    # Fig 6 (training_pipeline as_is) -> Fig 7 (training_pipeline to_be),
    # Fig 8 (promotion_gates as_is) -> Fig 9 (promotion_gates to_be)
    slots_and_variants = [(f["slot_key"], f["variant"]) for f in pub_figs]
    assert slots_and_variants == [
        ("system_context", "as_is"),
        ("deployment", "as_is"),
        ("deployment", "to_be"),
        ("data_flow", "as_is"),
        ("audit_chain", "as_is"),
        ("training_pipeline", "as_is"),
        ("training_pipeline", "to_be"),
        ("promotion_gates", "as_is"),
        ("promotion_gates", "to_be"),
    ]
    for fig in pub_figs:
        assert f"Figure {fig['published_number']}" in fig["published_caption"]
        assert len(fig["published_caption"]) <= 250
        if fig["variant"] == "to_be":
            assert fig["lifecycle_state"] == "roadmap"
            assert fig["roadmap_badge_present"] is True
            assert "roadmap" in fig["published_caption"].lower()

    chain = TFP.verify_audit_chain(approved_cfg, actor={"user": "orch-bot", "role": "orchestrator"})
    assert chain["valid"] is True
    assert chain["entries"] == 2


def test_negative_fail_closed_rules_and_idempotency(tmp_path):
    from orchestrator.decision_llm import technical_figure_pairs as TFP

    cfg = cfg_mod.load(None, env={})
    tfp_cfg = copy.deepcopy(cfg["technical_figure_pairs"])
    tfp_cfg["records_dir"] = str(tmp_path / "records")
    tfp_cfg["audit_log"] = str(tmp_path / "audit.jsonl")
    lead = {"user": "eng-lead", "role": "lead"}

    # 1. Attempting publish_as_is_to_be_pairs without owner_approved_publication fails closed
    with pytest.raises(TFP.TechnicalFigurePairsError) as exc_unapp:
        TFP.review_and_record_figure_pairs(
            tfp_cfg,
            review_id="bad-unapproved",
            decision="publish_as_is_to_be_pairs",
            rationale="Try publishing without owner sign-off",
            as_is_figures=_baseline_as_is_figures(),
            to_be_drafts=_drafted_to_be_pairs(),
            actor=lead,
        )
    assert exc_unapp.value.reason_code == "owner_approval_required_to_apply_to_be"

    approved_cfg = copy.deepcopy(tfp_cfg)
    approved_cfg["owner_approved_publication"] = True

    # 2. Missing one of the required technical figure drafts (e.g. promotion_gates omitted)
    missing_draft = _drafted_to_be_pairs()[:-1]

    # 3. Non-contiguous as-is numbering (gap: 1, 2, 3, 4, 5, 7)
    gapped_as_is = _baseline_as_is_figures()
    gapped_as_is[-1]["figure_number"] = 7

    # 4. Caption > 250 characters on a to-be draft
    overlong_drafts = _drafted_to_be_pairs()
    overlong_drafts[0]["caption"] = "[Roadmap] " + ("x" * 245)

    # 5. Caption empty on an as-is figure
    empty_caption_as_is = _baseline_as_is_figures()
    empty_caption_as_is[1]["caption"] = "   "

    # 6. To-be draft missing roadmap lifecycle_state or badge or roadmap caption label
    unmarked_lifecycle = _drafted_to_be_pairs()
    unmarked_lifecycle[1]["lifecycle_state"] = "active_baseline"

    unmarked_badge = _drafted_to_be_pairs()
    unmarked_badge[1]["roadmap_badge_present"] = False

    unmarked_caption = _drafted_to_be_pairs()
    unmarked_caption[1]["caption"] = "Target federated pipeline without the required marker word."

    # 7. To-be roadmap draft falsely claiming live production deployment
    live_claim_drafts = _drafted_to_be_pairs()
    live_claim_drafts[2]["caption"] = "[Roadmap] Currently running in production across both country clusters."

    # 8. Invalid decision mode
    cases = [
        (approved_cfg, "publish_as_is_to_be_pairs", _baseline_as_is_figures(), missing_draft, "missing_required_technical_figure"),
        (approved_cfg, "publish_as_is_to_be_pairs", gapped_as_is, _drafted_to_be_pairs(), "inconsistent_figure_numbering"),
        (approved_cfg, "publish_as_is_to_be_pairs", _baseline_as_is_figures(), overlong_drafts, "caption_exceeds_max_length"),
        (approved_cfg, "retain_as_is_only", empty_caption_as_is, _drafted_to_be_pairs(), "empty_figure_caption"),
        (approved_cfg, "publish_as_is_to_be_pairs", _baseline_as_is_figures(), unmarked_lifecycle, "to_be_figure_not_marked_roadmap"),
        (approved_cfg, "publish_as_is_to_be_pairs", _baseline_as_is_figures(), unmarked_badge, "to_be_figure_not_marked_roadmap"),
        (approved_cfg, "publish_as_is_to_be_pairs", _baseline_as_is_figures(), unmarked_caption, "to_be_figure_not_marked_roadmap"),
        (approved_cfg, "publish_as_is_to_be_pairs", _baseline_as_is_figures(), live_claim_drafts, "unproven_live_claim_on_roadmap_figure"),
        (approved_cfg, "invalid_decision", _baseline_as_is_figures(), _drafted_to_be_pairs(), "invalid_decision"),
        (approved_cfg, "retain_as_is_only", [], _drafted_to_be_pairs(), "empty_as_is_figures"),
    ]
    for idx, (c_in, dec, as_is_in, to_be_in, expected_code) in enumerate(cases):
        with pytest.raises(TFP.TechnicalFigurePairsError) as exc_info:
            TFP.review_and_record_figure_pairs(
                c_in,
                review_id=f"bad-case-{idx}",
                decision=dec,
                rationale="Negative test case",
                as_is_figures=as_is_in,
                to_be_drafts=to_be_in,
                actor=lead,
            )
        assert exc_info.value.reason_code == expected_code

    # Zero partial files or audit log created across all failures
    assert not pathlib.Path(tfp_cfg["records_dir"]).exists()
    assert not pathlib.Path(tfp_cfg["audit_log"]).exists()

    # Idempotency: identical replay returns idempotent_replay=True with writes=0; conflicting payload fails closed
    first = TFP.review_and_record_figure_pairs(
        tfp_cfg,
        review_id="idem-fig-01",
        decision="retain_as_is_only",
        rationale="Keep current figure numbering stable.",
        as_is_figures=_baseline_as_is_figures(),
        to_be_drafts=_drafted_to_be_pairs(),
        actor=lead,
    )
    second = TFP.review_and_record_figure_pairs(
        tfp_cfg,
        review_id="idem-fig-01",
        decision="retain_as_is_only",
        rationale="Keep current figure numbering stable.",
        as_is_figures=_baseline_as_is_figures(),
        to_be_drafts=_drafted_to_be_pairs(),
        actor=lead,
    )
    assert first["idempotent_replay"] is False
    assert second["idempotent_replay"] is True
    assert second["record_sha256"] == first["record_sha256"]
    assert second["io_usage"]["writes"] == 0
    assert TFP.verify_audit_chain(tfp_cfg, actor=lead)["entries"] == 1

    with pytest.raises(TFP.TechnicalFigurePairsError) as exc_conflict:
        TFP.review_and_record_figure_pairs(
            tfp_cfg,
            review_id="idem-fig-01",
            decision="retain_as_is_only",
            rationale="Different rationale mutating payload",
            as_is_figures=_baseline_as_is_figures(),
            to_be_drafts=_drafted_to_be_pairs(),
            actor=lead,
        )
    assert exc_conflict.value.reason_code == "conflicting_review_id_payload"


def test_rbac_tamper_detection_io_budget_and_static_hygiene(tmp_path):
    from orchestrator import static_io_rules as SIR
    from orchestrator.decision_llm import technical_figure_pairs as TFP

    cfg = cfg_mod.load(None, env={})
    tfp_cfg = copy.deepcopy(cfg["technical_figure_pairs"])
    tfp_cfg["records_dir"] = str(tmp_path / "records")
    tfp_cfg["audit_log"] = str(tmp_path / "audit.jsonl")
    lead = {"user": "eng-lead", "role": "lead"}

    # RBAC: viewer, release-manager, anonymous denied review & read; trainer allowed read but denied review
    for unpriv in (
        None,
        {"user": "anon", "role": ""},
        {"user": "v1", "role": "viewer"},
        {"user": "rm1", "role": "release-manager"},
    ):
        assert not auth.can((unpriv or {}).get("role"), "diagram.pairs.review")
        assert not auth.can((unpriv or {}).get("role"), "diagram.pairs.read")
        with pytest.raises(PermissionError):
            TFP.review_and_record_figure_pairs(
                tfp_cfg,
                review_id="unpriv-rev",
                decision="retain_as_is_only",
                rationale="Denied",
                as_is_figures=_baseline_as_is_figures(),
                to_be_drafts=_drafted_to_be_pairs(),
                actor=unpriv,
            )
        with pytest.raises(PermissionError):
            TFP.read_figure_pairs_record(tfp_cfg, review_id="unpriv-rev", actor=unpriv)
        with pytest.raises(PermissionError):
            TFP.verify_audit_chain(tfp_cfg, actor=unpriv)

    trainer = {"user": "tr1", "role": "trainer"}
    assert not auth.can("trainer", "diagram.pairs.review")
    assert auth.can("trainer", "diagram.pairs.read")
    with pytest.raises(PermissionError):
        TFP.review_and_record_figure_pairs(
            tfp_cfg,
            review_id="trainer-rev",
            decision="retain_as_is_only",
            rationale="Trainer cannot approve diagram publication",
            as_is_figures=_baseline_as_is_figures(),
            to_be_drafts=_drafted_to_be_pairs(),
            actor=trainer,
        )

    # Path traversal review_id rejected
    for bad_id in ("", "../escape", "nested/slash"):
        with pytest.raises(TFP.TechnicalFigurePairsError) as exc_id:
            TFP.review_and_record_figure_pairs(
                tfp_cfg,
                review_id=bad_id,
                decision="retain_as_is_only",
                rationale="Bad id",
                as_is_figures=_baseline_as_is_figures(),
                to_be_drafts=_drafted_to_be_pairs(),
                actor=lead,
            )
        assert exc_id.value.reason_code == "invalid_review_id"

    # Disabled policy fails closed
    dis_cfg = copy.deepcopy(tfp_cfg)
    dis_cfg["enabled"] = False
    with pytest.raises(TFP.TechnicalFigurePairsError) as exc_dis:
        TFP.review_and_record_figure_pairs(
            dis_cfg,
            review_id="dis-01",
            decision="retain_as_is_only",
            rationale="Disabled",
            as_is_figures=_baseline_as_is_figures(),
            to_be_drafts=_drafted_to_be_pairs(),
            actor=lead,
        )
    assert exc_dis.value.reason_code == "figure_pairs_policy_disabled"

    # Missing record fails closed
    with pytest.raises(TFP.TechnicalFigurePairsError) as exc_miss:
        TFP.read_figure_pairs_record(tfp_cfg, review_id="missing-id", actor=lead)
    assert exc_miss.value.reason_code == "record_not_found"

    # Persist one valid record, then verify I/O budget breach + record tamper + audit chain tamper
    TFP.review_and_record_figure_pairs(
        tfp_cfg,
        review_id="tamper-01",
        decision="retain_as_is_only",
        rationale="Baseline record for tamper test",
        as_is_figures=_baseline_as_is_figures(),
        to_be_drafts=_drafted_to_be_pairs(),
        actor=lead,
    )

    zero_read_cfg = copy.deepcopy(tfp_cfg)
    zero_read_cfg["io_budget"]["max_reads"] = 0
    with pytest.raises(TFP.TechnicalFigurePairsError) as exc_io:
        TFP.verify_audit_chain(zero_read_cfg, actor=lead)
    assert exc_io.value.reason_code == "io_budget_exceeded"

    rec_file = pathlib.Path(tfp_cfg["records_dir"]) / "tamper-01" / "figure_pairs_decision.json"
    rec_obj = json.loads(rec_file.read_text(encoding="utf-8"))
    rec_obj["published_figure_count"] = 99
    rec_file.write_text(json.dumps(rec_obj, sort_keys=True), encoding="utf-8")
    with pytest.raises(TFP.TechnicalFigurePairsError) as exc_rec_tamper:
        TFP.read_figure_pairs_record(tfp_cfg, review_id="tamper-01", actor=lead)
    assert exc_rec_tamper.value.reason_code == "decision_record_tampered"

    audit_p = pathlib.Path(tfp_cfg["audit_log"])
    lines = audit_p.read_text(encoding="utf-8").splitlines()
    tampered_audit = json.loads(lines[0])
    tampered_audit["published_figure_count"] = 42
    lines[0] = json.dumps(tampered_audit, sort_keys=True)
    audit_p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(TFP.TechnicalFigurePairsError) as exc_aud_tamper:
        TFP.verify_audit_chain(tfp_cfg, actor=lead)
    assert exc_aud_tamper.value.reason_code == "audit_chain_tampered"

    # Static hygiene: zero direct env reads outside config.py, zero redis imports, zero new static I/O findings
    mod_path = ROOT / "src" / "orchestrator" / "decision_llm" / "technical_figure_pairs.py"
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
