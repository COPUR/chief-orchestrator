"""Red-first TDD unit & acceptance tests for PLT-54:
[OPS-RULES] Agent operating rules — no card, no work; WIP cap; agents cannot Done;
PR+SHA mandatory; no direct push to main; human gates on DEC.

Trace: PLT-54 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-54
Gherkin: features/backlog/plt_54.feature
"""

from __future__ import annotations

import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_54.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "ops-rules-ev-pnc-tribe.md"


def test_plt_54_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_54.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@PLT-54", "@OPS-RULES", "@UC-PLT-BACKLOG", "@PLT-FS-BACKLOG", "@PLT-F-54"} <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_single_loader_ops_rules_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.ops_rules_env({})
    assert defaults["enabled"] is True
    assert defaults["wip_limit"] == 2
    assert defaults["dec_board"] == "DEC"
    assert defaults["done_roles"] == ("cicd-agent", "product-owner")

    strict_wip1 = config.ops_rules_env(
        {
            "CHIEF_OPS_RULES_ENABLED": "true",
            "CHIEF_OPS_RULES_WIP_LIMIT": "1",
            "CHIEF_OPS_RULES_DEC_BOARD": "DEC",
        }
    )
    assert strict_wip1["wip_limit"] == 1

    disabled = config.ops_rules_env({"CHIEF_OPS_RULES_ENABLED": "false"})
    assert disabled["enabled"] is False

    for bad_env in (
        {"CHIEF_OPS_RULES_ENABLED": "maybe"},
        {"CHIEF_OPS_RULES_WIP_LIMIT": "0"},
        {"CHIEF_OPS_RULES_WIP_LIMIT": "99"},
        {"CHIEF_OPS_RULES_WIP_LIMIT": "not-an-int"},
        {"CHIEF_OPS_RULES_DEC_BOARD": "   "},
    ):
        with pytest.raises(config.ConfigError):
            config.ops_rules_env(bad_env)


def test_valid_transitions_in_review_cicd_done_dec_routing_and_markdown_doc():
    from orchestrator import config, ops_rules

    assert DOC_PATH.is_file(), f"missing canonical OPS-RULES doc: {DOC_PATH}"
    doc_errors = ops_rules.validate_ops_rules_markdown(DOC_PATH.read_text(encoding="utf-8"))
    assert doc_errors == [], f"OPS-RULES markdown errors: {doc_errors}"

    policy = ops_rules.OpsRulesPolicy.from_env(config.ops_rules_env({}))

    # 1. Valid squad agent transition to In Review with card tag in branch + PR title, PR URL + 40-hex SHA.
    req_in_review = ops_rules.TransitionRequest(
        actor_role="squad-agent",
        card_id="PLT-54",
        branch="feat/plt_54-backlog",
        pr_title="feat(plt-54): codify [OPS-RULES] operating rules engine",
        target_column="In Review",
        agent_status="Working",
        self_assigned=True,
        current_wip=2,
        pr_url="https://github.com/COPUR/chief-orchestrator/pull/288",
        head_sha="0123456789abcdef0123456789abcdef01234567",
        ci_green=True,
    )
    verdict = ops_rules.evaluate_transition(req_in_review, policy)
    assert verdict.allowed is True
    assert verdict.violations == ()

    # Idempotency: re-evaluating identical request returns identical verdict.
    assert ops_rules.evaluate_transition(req_in_review, policy) == verdict

    # 2. Valid Done transition by cicd-agent after PR merged and CI green.
    req_done = ops_rules.TransitionRequest(
        actor_role="cicd-agent",
        card_id="PLT-54",
        branch="feat/plt_54-backlog",
        pr_title="[PLT-54] enforce OPS-RULES",
        target_column="Done",
        agent_status="Working",
        self_assigned=True,
        current_wip=1,
        pr_url="https://github.com/COPUR/chief-orchestrator/pull/288",
        head_sha="fedcba9876543210fedcba9876543210fedcba98",
        ci_green=True,
        pr_merged=True,
    )
    assert ops_rules.evaluate_transition(req_done, policy).allowed is True

    # 3. Valid Decision Needed park routed to DEC board.
    req_dec = ops_rules.TransitionRequest(
        actor_role="squad-agent",
        card_id="PLT-54",
        branch="feat/plt_54-backlog",
        pr_title="feat(plt-54): park question",
        target_column="Decision Needed",
        agent_status="Claimed",
        self_assigned=True,
        current_wip=1,
        undecidable=True,
        dec_card_id="DEC-12",
    )
    assert ops_rules.evaluate_transition(req_dec, policy).allowed is True


def test_ops_rules_fail_closed_on_all_six_rule_violations():
    from orchestrator import config, ops_rules

    policy_wip1 = ops_rules.OpsRulesPolicy.from_env(
        config.ops_rules_env({"CHIEF_OPS_RULES_WIP_LIMIT": "1"})
    )
    base = dict(
        actor_role="squad-agent",
        card_id="PLT-54",
        branch="feat/plt_54-backlog",
        pr_title="feat(plt-54): enforce ops rules",
        target_column="In Review",
        agent_status="Working",
        self_assigned=True,
        current_wip=1,
        pr_url="https://github.com/COPUR/chief-orchestrator/pull/288",
        head_sha="0123456789abcdef0123456789abcdef01234567",
        ci_green=True,
    )

    # Rule 1: No card, no work (missing card_id, or missing card tag in branch / PR title).
    v_no_card = ops_rules.evaluate_transition(
        ops_rules.TransitionRequest(**{**base, "card_id": ""}), policy_wip1
    )
    assert not v_no_card.allowed and "RULE_1_NO_CARD_NO_WORK" in v_no_card.violations

    v_no_branch_tag = ops_rules.evaluate_transition(
        ops_rules.TransitionRequest(**{**base, "branch": "feat/untagged-work"}), policy_wip1
    )
    assert not v_no_branch_tag.allowed and "RULE_1_CARD_TAG_MISSING" in v_no_branch_tag.violations

    # Rule 2: Pull & WIP cap (pushed by someone else, invalid agent_status, or current_wip > wip_limit).
    v_wip = ops_rules.evaluate_transition(
        ops_rules.TransitionRequest(**{**base, "current_wip": 2}), policy_wip1
    )
    assert not v_wip.allowed and "RULE_2_WIP_LIMIT_EXCEEDED" in v_wip.violations

    v_push_assign = ops_rules.evaluate_transition(
        ops_rules.TransitionRequest(**{**base, "self_assigned": False}), policy_wip1
    )
    assert not v_push_assign.allowed and "RULE_2_PULL_SELF_ASSIGN_REQUIRED" in v_push_assign.violations

    # Rule 3: Squad agents / Kai cannot close to Done.
    for forbidden_actor in ("squad-agent", "kai", "member"):
        v_done = ops_rules.evaluate_transition(
            ops_rules.TransitionRequest(
                **{**base, "actor_role": forbidden_actor, "target_column": "Done", "pr_merged": True}
            ),
            policy_wip1,
        )
        assert not v_done.allowed and "RULE_3_AGENTS_CANNOT_CLOSE_DONE" in v_done.violations

    # Even cicd-agent cannot move to Done if PR is not merged or CI is not green.
    v_unmerged_done = ops_rules.evaluate_transition(
        ops_rules.TransitionRequest(
            **{**base, "actor_role": "cicd-agent", "target_column": "Done", "pr_merged": False}
        ),
        policy_wip1,
    )
    assert not v_unmerged_done.allowed and "RULE_3_DONE_REQUIRES_MERGED_GREEN_PR" in v_unmerged_done.violations

    # Rule 4: PR + 40-hex SHA mandatory before In Review (or Done); fabricated/short SHA rejected.
    v_no_pr = ops_rules.evaluate_transition(
        ops_rules.TransitionRequest(**{**base, "pr_url": "", "head_sha": "short"}), policy_wip1
    )
    assert not v_no_pr.allowed and "RULE_4_PR_AND_SHA_MANDATORY" in v_no_pr.violations

    # Rule 5: No direct push to main/master.
    v_main_push = ops_rules.evaluate_transition(
        ops_rules.TransitionRequest(**{**base, "branch": "main"}), policy_wip1
    )
    assert not v_main_push.allowed and "RULE_5_NO_DIRECT_MAIN_PUSH" in v_main_push.violations

    # Rule 6: Human gates on DEC — undecidable items must park in Decision Needed with a DEC-* card.
    v_undecided_no_dec = ops_rules.evaluate_transition(
        ops_rules.TransitionRequest(**{**base, "undecidable": True, "dec_card_id": ""}),
        policy_wip1,
    )
    assert not v_undecided_no_dec.allowed and "RULE_6_HUMAN_GATE_ON_DEC_REQUIRED" in v_undecided_no_dec.violations

    # Standup 4-line validator: missing evidence must say "bulunamadı" or valid PR+SHA, never invent links.
    bad_standup = ops_rules.validate_standup_reply(
        held_card="PLT-54",
        since_last="https://example.com/fake-pr",
        next_step="finish tests",
        blocker="yok",
    )
    assert not bad_standup.allowed

    incomplete_standup = ops_rules.validate_standup_reply(
        held_card="",
        since_last="yok",
        next_step="",
        blocker="",
    )
    assert not incomplete_standup.allowed
    assert "STANDUP_HELD_CARD_REQUIRED" in incomplete_standup.violations
    assert "STANDUP_FIELDS_INCOMPLETE" in incomplete_standup.violations

    pr_sha_standup = ops_rules.validate_standup_reply(
        held_card="PLT-54",
        since_last="https://github.com/COPUR/chief-orchestrator/pull/288 @ 0123456789abcdef0123456789abcdef01234567",
        next_step="await CI and review",
        blocker="yok",
    )
    assert pr_sha_standup.allowed

    ok_standup = ops_rules.validate_standup_reply(
        held_card="PLT-54",
        since_last="bulunamadı",
        next_step="open PR with 40-char head SHA",
        blocker="yok",
    )
    assert ok_standup.allowed

    # Additional branch coverage: disabled policy fail-closed, missing PR title card tag, invalid agent status.
    disabled_policy = ops_rules.OpsRulesPolicy.from_env(
        config.ops_rules_env({"CHIEF_OPS_RULES_ENABLED": "false"})
    )
    v_disabled = ops_rules.evaluate_transition(ops_rules.TransitionRequest(**base), disabled_policy)
    assert not v_disabled.allowed and v_disabled.violations == ("OPS_RULES_DISABLED_FAIL_CLOSED",)

    v_no_pr_title_tag = ops_rules.evaluate_transition(
        ops_rules.TransitionRequest(**{**base, "pr_title": "feat: untagged pr title"}), policy_wip1
    )
    assert not v_no_pr_title_tag.allowed and "RULE_1_CARD_TAG_MISSING" in v_no_pr_title_tag.violations

    v_both_untagged = ops_rules.evaluate_transition(
        ops_rules.TransitionRequest(
            **{**base, "branch": "feat/untagged", "pr_title": "feat: untagged"}
        ),
        policy_wip1,
    )
    assert v_both_untagged.violations.count("RULE_1_CARD_TAG_MISSING") == 1

    v_bad_status = ops_rules.evaluate_transition(
        ops_rules.TransitionRequest(**{**base, "agent_status": "Paused"}), policy_wip1
    )
    assert not v_bad_status.allowed and "RULE_2_AGENT_STATUS_INVALID" in v_bad_status.violations

    # Markdown validator fails closed on missing rule headings or PII leak.
    assert ops_rules.validate_ops_rules_markdown("# Incomplete\n") != []
    good_md = DOC_PATH.read_text(encoding="utf-8")
    assert any(
        "anonymity" in e
        for e in ops_rules.validate_ops_rules_markdown(good_md + "\nContact: test@gmail.com\n")
    )
