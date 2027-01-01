"""Red-first TDD unit & acceptance tests for PLT-67:
Eski incelemesiz (PR'sız) ana dal commit'lerinin envanteri — silinmeyecek (20 EV PnC repos, 96 commits).

Trace: PLT-67 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-67 / UC-PLT-42 / PLT-FS-07 / PLT-F50
Gherkin: features/backlog/plt_67.feature
"""

from __future__ import annotations

import copy
import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_67.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-67-prless-main-commits-inventory.md"
JSON_PATH = ROOT / "docs" / "adoption" / "plt-67-prless-main-commits-inventory.json"


def test_plt_67_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_67.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@PLT-67",
        "@UC-PLT-BACKLOG",
        "@PLT-FS-BACKLOG",
        "@PLT-F-67",
        "@UC-PLT-42",
        "@PLT-FS-07",
        "@PLT-F50",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_single_loader_legacy_prless_inventory_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.legacy_prless_inventory_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-67"
    assert defaults["dec_card_id"] == "DEC-41"
    assert defaults["expected_repo_count"] == 20
    assert defaults["expected_commit_count"] == 96
    assert defaults["preserve_history"] is True
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/legacy-commit-inventory/repo-ci-guardrails/mvp-1/unreviewed-main-commits/v01/inventory-legacy-commits"
    )

    disabled = config.legacy_prless_inventory_env({"CHIEF_PRLESS_INV_ENABLED": "false"})
    assert disabled["enabled"] is False

    for bad_env in (
        {"CHIEF_PRLESS_INV_ENABLED": "maybe"},
        {"CHIEF_PRLESS_INV_CARD_ID": "bad"},
        {"CHIEF_PRLESS_INV_DEC_CARD": "WRONG-1"},
        {"CHIEF_PRLESS_INV_PRESERVE_HISTORY": "false"},
        {"CHIEF_PRLESS_INV_WORKFLOW_ID": "/short/path"},
    ):
        with pytest.raises(config.ConfigError):
            config.legacy_prless_inventory_env(bad_env)


def test_canonical_96_commit_inventory_across_20_repos_and_preserve_history_policy():
    from orchestrator import config, legacy_prless_inventory as inv

    assert DOC_PATH.is_file(), f"missing canonical PLT-67 markdown inventory: {DOC_PATH}"
    assert JSON_PATH.is_file(), f"missing canonical PLT-67 JSON inventory: {JSON_PATH}"

    policy = inv.PrlessInventoryPolicy.from_env(config.legacy_prless_inventory_env({}))
    records = inv.load_canonical_inventory(JSON_PATH)
    assert len(records) == 96

    verdict = inv.validate_inventory(records, policy)
    assert verdict.valid is True, f"inventory validation errors: {verdict.errors}"
    assert verdict.repo_count == 20
    assert verdict.commit_count == 96

    md_errors = inv.validate_inventory_markdown(DOC_PATH.read_text(encoding="utf-8"))
    assert md_errors == [], f"PLT-67 markdown errors: {md_errors}"

    # Read-only inventory audit keeping DEC-41 open is allowed.
    act_ok = inv.evaluate_history_action(
        action="record_inventory_note",
        actor_role="platform-agent",
        close_dec_card=False,
        policy=policy,
    )
    assert act_ok.allowed is True and act_ok.violations == ()

    # Revert via PR is ONLY allowed when accompanied by a separate Accepted owner DEC card.
    rev_ok = inv.evaluate_history_action(
        action="revert_via_pr",
        actor_role="platform-agent",
        close_dec_card=False,
        separate_revert_dec_card="DEC-55",
        separate_revert_dec_status="Accepted",
        policy=policy,
    )
    assert rev_ok.allowed is True


def test_inventory_and_history_actions_fail_closed_on_delete_revert_dec_close_or_unverified_rows():
    from orchestrator import config, legacy_prless_inventory as inv

    policy = inv.PrlessInventoryPolicy.from_env(config.legacy_prless_inventory_env({}))
    disabled = inv.PrlessInventoryPolicy.from_env(
        config.legacy_prless_inventory_env({"CHIEF_PRLESS_INV_ENABLED": "false"})
    )

    assert not inv.evaluate_history_action(
        action="record_inventory_note", actor_role="platform-agent", close_dec_card=False, policy=disabled
    ).allowed

    # Deleting commits or rewriting git history on main is ALWAYS forbidden.
    for forbidden_act in ("delete_commit", "force_push_rewrite"):
        v = inv.evaluate_history_action(
            action=forbidden_act,
            actor_role="product-owner",
            close_dec_card=False,
            policy=policy,
        )
        assert not v.allowed and "PRLESS_INV_HISTORY_DELETION_FORBIDDEN" in v.violations

    # Revert without a separate Accepted owner DEC card fails closed.
    v_rev = inv.evaluate_history_action(
        action="revert_via_pr",
        actor_role="platform-agent",
        close_dec_card=False,
        separate_revert_dec_card="",
        separate_revert_dec_status="Proposed",
        policy=policy,
    )
    assert not v_rev.allowed and "PRLESS_INV_REVERT_REQUIRES_SEPARATE_PO_DEC" in v_rev.violations

    # Non-PO closing DEC-41 fails closed.
    v_close = inv.evaluate_history_action(
        action="record_inventory_note",
        actor_role="platform-agent",
        close_dec_card=True,
        policy=policy,
    )
    assert not v_close.allowed and "PRLESS_INV_ONLY_PO_CAN_CLOSE_DEC" in v_close.violations

    # Unknown action fails closed.
    v_unk = inv.evaluate_history_action(
        action="unknown_op",
        actor_role="platform-agent",
        close_dec_card=False,
        policy=policy,
    )
    assert not v_unk.allowed and "PRLESS_INV_UNKNOWN_ACTION" in v_unk.violations

    # Mutating inventory rows: count mismatch, unverified row without "doğrulanamadı", or bad URL/SHA fails closed.
    records = inv.load_canonical_inventory(JSON_PATH)
    truncated = records[:-1]
    v_trunc = inv.validate_inventory(truncated, policy)
    assert not v_trunc.valid and any("count" in e for e in v_trunc.errors)

    suspect_missing_marker = copy.deepcopy(records)
    suspect_missing_marker[0]["sha"] = "short"
    suspect_missing_marker[0]["verification"] = "verified"
    v_suspect = inv.validate_inventory(suspect_missing_marker, policy)
    assert not v_suspect.valid and any("doğrulanamadı" in e or "40-char" in e for e in v_suspect.errors)

    # Honest "doğrulanamadı" marker is explicitly recognized when verification cannot confirm full metadata.
    honest_unverified = copy.deepcopy(records)
    honest_unverified[0]["verification"] = "doğrulanamadı"
    honest_unverified[0]["subject"] = "doğrulanamadı"
    v_honest = inv.validate_inventory(honest_unverified, policy, allow_unverified=True)
    assert v_honest.valid is True and v_honest.unverified_count == 1


def test_inventory_digest_idempotency_and_markdown_hygiene():
    from orchestrator import config, legacy_prless_inventory as inv

    policy = inv.PrlessInventoryPolicy.from_env(config.legacy_prless_inventory_env({}))
    records = inv.load_canonical_inventory(JSON_PATH)

    d1 = inv.render_inventory_digest(records, policy)
    d2 = inv.render_inventory_digest(records, policy)
    assert d1 == d2
    assert "PLT-67" in d1 and "96" in d1 and "EV_PnC_Consent_contracts: 9" in d1

    assert inv.validate_inventory_markdown("# Incomplete\n") != []
    good_md = DOC_PATH.read_text(encoding="utf-8")
    assert any(
        "anonymity" in err
        for err in inv.validate_inventory_markdown(good_md + "\nLeak: person@gmail.com\n")
    )
