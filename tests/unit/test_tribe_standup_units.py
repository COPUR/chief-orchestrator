"""Red-first TDD unit & acceptance tests for PLT-55:
[STATUS-STANDUP 2026-12-03] Squad statü toplantısı — cevaplar WIP kartlarına yorum olarak.

Trace: PLT-55 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-55 / UC-PLT-50 / PLT-FS-08 / PLT-F63
Gherkin: features/backlog/plt_55.feature
"""

from __future__ import annotations

import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_55.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "status-standup-2026-12-03.md"


def test_plt_55_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_55.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@PLT-55",
        "@UC-PLT-BACKLOG",
        "@PLT-FS-BACKLOG",
        "@PLT-F-55",
        "@UC-PLT-50",
        "@PLT-FS-08",
        "@PLT-F63",
        "@STATUS-STANDUP",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_single_loader_tribe_standup_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.tribe_standup_env({})
    assert defaults["enabled"] is True
    assert defaults["standup_card_id"] == "PLT-55"
    assert defaults["ceremony_date"] == "2026-12-03"
    assert defaults["dec_board"] == "DEC"
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/daily-tribe-standup/program-docs-governance/mvp-1/squad-status-ceremony/v01/record-daily-standup"
    )

    custom = config.tribe_standup_env(
        {
            "CHIEF_STANDUP_ENABLED": "false",
            "CHIEF_STANDUP_CARD_ID": "PLT-99",
            "CHIEF_STANDUP_DATE": "2026-12-04",
            "CHIEF_STANDUP_DEC_BOARD": "DEC",
        }
    )
    assert custom["enabled"] is False
    assert custom["standup_card_id"] == "PLT-99"
    assert custom["ceremony_date"] == "2026-12-04"

    for bad_env in (
        {"CHIEF_STANDUP_ENABLED": "maybe"},
        {"CHIEF_STANDUP_CARD_ID": "invalid"},
        {"CHIEF_STANDUP_DATE": "03-12-2026"},
        {"CHIEF_STANDUP_DEC_BOARD": "   "},
        {"CHIEF_STANDUP_WORKFLOW_ID": "not-a-7-segment-id"},
    ):
        with pytest.raises(config.ConfigError):
            config.tribe_standup_env(bad_env)


def test_valid_4_line_turkish_standup_replies_routing_and_2026_12_03_roster():
    from orchestrator import config, tribe_standup

    assert DOC_PATH.is_file(), f"missing canonical standup doc: {DOC_PATH}"
    doc_errors = tribe_standup.validate_standup_markdown(DOC_PATH.read_text(encoding="utf-8"))
    assert doc_errors == [], f"standup markdown errors: {doc_errors}"

    policy = tribe_standup.StandupPolicy.from_env(config.tribe_standup_env({}))
    roster = tribe_standup.BASELINE_2026_12_03_ROSTER
    assert set(roster) == {"CON", "NAV", "PLT", "ROA", "SEC", "TEL", "PAY", "INV"}
    assert roster["CON"].mcp_port == 7102 and roster["CON"].wip_cards == ("CON-3",)
    assert roster["PAY"].mcp_port == 7107 and roster["PAY"].wip_cards == ()
    assert roster["INV"].mcp_port == 7106 and roster["INV"].wip_cards == ()

    # 1. Squad WITH active WIP card posts to its own WIP card via its own MCP with 'bulunamadı' + DEC blocker.
    con_body = "\n".join(
        [
            "1. Tuttuğum kart: CON-3 [WS-Consent-registry]",
            "2. Son standup'tan beri yaptığım: bulunamadı",
            "3. Sıradaki: feat/con-3-walking-skeleton dalından PR açıp 40 haneli SHA paylaşmak",
            "4. Engel: CON-2 için DEC-29 PO kararı bekleniyor",
        ]
    )
    parsed_con = tribe_standup.parse_four_line_reply(con_body)
    assert parsed_con.held_card.startswith("CON-3")
    assert parsed_con.since_last == "bulunamadı"

    sub_con = tribe_standup.StandupSubmission(
        squad="CON",
        mcp_server="kaneo-consent",
        target_card_id="CON-3",
        comment_body=con_body,
        requires_human_decision=True,
        dec_card_id="DEC-29",
    )
    v_con = tribe_standup.evaluate_standup_submission(sub_con, policy, roster=roster)
    assert v_con.allowed is True and v_con.violations == ()

    # 2. Squad WITHOUT active WIP card (PAY) posts to standup card PLT-55 via kaneo-payments with 'yok'.
    pay_body = "\n".join(
        [
            "1. Tuttuğum kart: yok",
            "2. Son standup'tan beri yaptığım: yok",
            "3. Sıradaki: PAY backlog'dan ilk kartı pull edip WIP=1 ile başlatmak",
            "4. Engel: yok",
        ]
    )
    sub_pay = tribe_standup.StandupSubmission(
        squad="PAY",
        mcp_server="kaneo-payments",
        target_card_id="PLT-55",
        comment_body=pay_body,
    )
    v_pay = tribe_standup.evaluate_standup_submission(sub_pay, policy, roster=roster)
    assert v_pay.allowed is True

    # 3. Squad WITH active WIP card (PLT) posts verified GitHub PR URL + 40-char lowercase hex SHA.
    plt_body = "\n".join(
        [
            "1. Tuttuğum kart: PLT-7 [WS-docs]",
            "2. Son standup'tan beri yaptığım: https://github.com/COPUR/EV_PNC_docs/pull/105 0123456789abcdef0123456789abcdef01234567",
            "3. Sıradaki: CI sonucunu doğrulayıp In Review'a taşımak",
            "4. Engel: yok",
        ]
    )
    sub_plt = tribe_standup.StandupSubmission(
        squad="PLT",
        mcp_server="kaneo-platform",
        target_card_id="PLT-7",
        comment_body=plt_body,
    )
    assert tribe_standup.evaluate_standup_submission(sub_plt, policy, roster=roster).allowed is True


def test_standup_fails_closed_on_spoofing_wrong_target_missing_sha_done_and_bad_format():
    from orchestrator import config, tribe_standup

    policy = tribe_standup.StandupPolicy.from_env(config.tribe_standup_env({}))
    roster = tribe_standup.BASELINE_2026_12_03_ROSTER

    good_con_body = "\n".join(
        [
            "1. Tuttuğum kart: CON-3",
            "2. Son standup'tan beri yaptığım: bulunamadı",
            "3. Sıradaki: PR açmak",
            "4. Engel: yok",
        ]
    )

    # Disabled policy fails closed.
    disabled = tribe_standup.StandupPolicy.from_env(
        config.tribe_standup_env({"CHIEF_STANDUP_ENABLED": "false"})
    )
    v_dis = tribe_standup.evaluate_standup_submission(
        tribe_standup.StandupSubmission("CON", "kaneo-consent", "CON-3", good_con_body),
        disabled,
        roster=roster,
    )
    assert not v_dis.allowed and v_dis.violations == ("STANDUP_POLICY_DISABLED_FAIL_CLOSED",)

    # Unknown squad rejected.
    v_unknown = tribe_standup.evaluate_standup_submission(
        tribe_standup.StandupSubmission("XYZ", "kaneo-xyz", "PLT-55", good_con_body),
        policy,
        roster=roster,
    )
    assert not v_unknown.allowed and "STANDUP_UNKNOWN_SQUAD" in v_unknown.violations

    # Cross-squad MCP spoofing rejected.
    v_spoof = tribe_standup.evaluate_standup_submission(
        tribe_standup.StandupSubmission("CON", "kaneo-payments", "CON-3", good_con_body),
        policy,
        roster=roster,
    )
    assert not v_spoof.allowed and "STANDUP_MCP_IDENTITY_MISMATCH" in v_spoof.violations

    # Squad with WIP posting on PLT-55 instead of its WIP card rejected; WIP-less squad posting on random card rejected.
    v_wrong_wip_target = tribe_standup.evaluate_standup_submission(
        tribe_standup.StandupSubmission("CON", "kaneo-consent", "PLT-55", good_con_body),
        policy,
        roster=roster,
    )
    assert not v_wrong_wip_target.allowed and "STANDUP_TARGET_MUST_BE_OWN_WIP_CARD" in v_wrong_wip_target.violations

    pay_body = "\n".join(
        [
            "1. Tuttuğum kart: yok",
            "2. Son standup'tan beri yaptığım: yok",
            "3. Sıradaki: kart çekmek",
            "4. Engel: yok",
        ]
    )
    v_wrong_no_wip_target = tribe_standup.evaluate_standup_submission(
        tribe_standup.StandupSubmission("PAY", "kaneo-payments", "PAY-1", pay_body),
        policy,
        roster=roster,
    )
    assert (
        not v_wrong_no_wip_target.allowed
        and "STANDUP_NO_WIP_MUST_COMMENT_ON_STANDUP_CARD" in v_wrong_no_wip_target.violations
    )

    # Attempting to move card to Done during standup rejected.
    v_done = tribe_standup.evaluate_standup_submission(
        tribe_standup.StandupSubmission(
            "CON", "kaneo-consent", "CON-3", good_con_body, proposed_status="Done"
        ),
        policy,
        roster=roster,
    )
    assert not v_done.allowed and "STANDUP_FORBIDS_DONE_TRANSITION" in v_done.violations

    # Human decision blocker without DEC-<n> card rejected.
    v_no_dec = tribe_standup.evaluate_standup_submission(
        tribe_standup.StandupSubmission(
            "NAV",
            "kaneo-navigation",
            "NAV-2",
            "\n".join(
                [
                    "1. Tuttuğum kart: NAV-2",
                    "2. Son standup'tan beri yaptığım: yok",
                    "3. Sıradaki: repo kararı beklemek",
                    "4. Engel: EV_PNC_mobile repo yok",
                ]
            ),
            requires_human_decision=True,
            dec_card_id="",
        ),
        policy,
        roster=roster,
    )
    assert not v_no_dec.allowed and "STANDUP_HUMAN_DECISION_REQUIRES_DEC_CARD" in v_no_dec.violations

    # Fabricated PR link or short SHA rejected; malformed 4-line body rejected; held_card mismatch rejected.
    bad_ev_body = "\n".join(
        [
            "1. Tuttuğum kart: CON-3",
            "2. Son standup'tan beri yaptığım: https://github.com/COPUR/EV_PnC_Consent_registry/pull/9 shortsha",
            "3. Sıradaki: merge beklemek",
            "4. Engel: yok",
        ]
    )
    v_bad_ev = tribe_standup.evaluate_standup_submission(
        tribe_standup.StandupSubmission("CON", "kaneo-consent", "CON-3", bad_ev_body),
        policy,
        roster=roster,
    )
    assert not v_bad_ev.allowed and "STANDUP_EVIDENCE_MUST_BE_PR_AND_40HEX_SHA_OR_YOK_BULUNAMADI" in v_bad_ev.violations

    mismatch_held_body = "\n".join(
        [
            "1. Tuttuğum kart: yok",
            "2. Son standup'tan beri yaptığım: bulunamadı",
            "3. Sıradaki: PR açmak",
            "4. Engel: yok",
        ]
    )
    v_held_mismatch = tribe_standup.evaluate_standup_submission(
        tribe_standup.StandupSubmission("CON", "kaneo-consent", "CON-3", mismatch_held_body),
        policy,
        roster=roster,
    )
    assert not v_held_mismatch.allowed and "STANDUP_HELD_CARD_MISMATCH" in v_held_mismatch.violations

    for malformed in (
        "tek satır",
        "1. Tuttuğum kart:\n2. Son standup'tan beri yaptığım: yok\n3. Sıradaki: x\n4. Engel: yok",
        "1. Wrong label: CON-3\n2. Wrong: yok\n3. Wrong: x\n4. Wrong: yok",
    ):
        v_mal = tribe_standup.evaluate_standup_submission(
            tribe_standup.StandupSubmission("CON", "kaneo-consent", "CON-3", malformed),
            policy,
            roster=roster,
        )
        assert not v_mal.allowed


def test_standup_ledger_idempotency_summary_and_markdown_hygiene(tmp_path):
    from orchestrator import config, tribe_standup

    policy = tribe_standup.StandupPolicy.from_env(config.tribe_standup_env({}))
    roster = tribe_standup.BASELINE_2026_12_03_ROSTER
    ledger = tribe_standup.StandupLedger(tmp_path / "standup-2026-12-03.json", policy=policy, roster=roster)

    con_sub = tribe_standup.StandupSubmission(
        squad="CON",
        mcp_server="kaneo-consent",
        target_card_id="CON-3",
        comment_body="\n".join(
            [
                "1. Tuttuğum kart: CON-3",
                "2. Son standup'tan beri yaptığım: bulunamadı",
                "3. Sıradaki: PR açmak",
                "4. Engel: DEC-29 bekleniyor",
            ]
        ),
        requires_human_decision=True,
        dec_card_id="DEC-29",
    )
    first = ledger.record(con_sub)
    assert first["recorded"] is True and first["duplicate"] is False

    # Re-submitting identical reply is idempotent: no duplicate record written.
    second = ledger.record(con_sub)
    assert second["recorded"] is False and second["duplicate"] is True
    assert len(ledger.entries()) == 1

    # Invalid submission fails closed without mutating the ledger file.
    bad_sub = tribe_standup.StandupSubmission("CON", "kaneo-payments", "PLT-55", "bozuk yorum")
    rejected = ledger.record(bad_sub)
    assert rejected["recorded"] is False and rejected["violations"]
    assert len(ledger.entries()) == 1

    summary = ledger.render_kai_digest()
    assert "PLT-55" in summary and "2026-12-03" in summary and "CON" in summary
    assert "Eksik squadlar:" in summary and "INV" in summary

    # Markdown validator catches missing required sections and personal email/path leaks.
    assert tribe_standup.validate_standup_markdown("# Missing sections\n") != []
    good_md = DOC_PATH.read_text(encoding="utf-8")
    assert any(
        "anonymity" in err
        for err in tribe_standup.validate_standup_markdown(good_md + "\nLeak: user@gmail.com\n")
    )
