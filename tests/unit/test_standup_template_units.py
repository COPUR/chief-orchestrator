"""Red-first TDD unit & acceptance tests for PLT-56:
[STANDUP-TEMPLATE] Günlük standup kuralı ve şablonu (her iş günü).

Trace: PLT-56 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-56 / UC-PLT-50 / PLT-FS-08 / PLT-F88
Gherkin: features/backlog/plt_56.feature
"""

from __future__ import annotations

import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_56.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "daily-standup-template.md"


def test_plt_56_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_56.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@PLT-56",
        "@UC-PLT-BACKLOG",
        "@PLT-FS-BACKLOG",
        "@PLT-F-56",
        "@UC-PLT-50",
        "@PLT-FS-08",
        "@PLT-F88",
        "@STANDUP-TEMPLATE",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_single_loader_standup_template_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.standup_template_env({})
    assert defaults["enabled"] is True
    assert defaults["board"] == "PLT"
    assert defaults["schedule_time_utc3"] == "09:00"
    assert defaults["priority"] == "no-priority"
    assert defaults["allowed_creators"] == ("kai", "po-assistant", "product-owner")
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/daily-tribe-standup/program-docs-governance/mvp-1/standup-rule-template/v01/create-standup-from-template"
    )

    custom = config.standup_template_env(
        {
            "CHIEF_STANDUP_TEMPLATE_ENABLED": "false",
            "CHIEF_STANDUP_TEMPLATE_BOARD": "PLT",
            "CHIEF_STANDUP_TEMPLATE_TIME_UTC3": "09:30",
            "CHIEF_STANDUP_TEMPLATE_PRIORITY": "no-priority",
        }
    )
    assert custom["enabled"] is False
    assert custom["schedule_time_utc3"] == "09:30"

    for bad_env in (
        {"CHIEF_STANDUP_TEMPLATE_ENABLED": "maybe"},
        {"CHIEF_STANDUP_TEMPLATE_BOARD": "   "},
        {"CHIEF_STANDUP_TEMPLATE_TIME_UTC3": "25:99"},
        {"CHIEF_STANDUP_TEMPLATE_PRIORITY": "urgent"},
        {"CHIEF_STANDUP_TEMPLATE_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.standup_template_env(bad_env)


def test_weekday_standup_card_creation_template_body_and_non_close_previous():
    from orchestrator import config, standup_template

    assert DOC_PATH.is_file(), f"missing canonical template doc: {DOC_PATH}"
    doc_errors = standup_template.validate_standup_template_markdown(DOC_PATH.read_text(encoding="utf-8"))
    assert doc_errors == [], f"standup template markdown errors: {doc_errors}"

    policy = standup_template.StandupTemplatePolicy.from_env(config.standup_template_env({}))

    # 2026-12-04 is a Friday (weekday); Kai opens [STATUS-STANDUP 2026-12-04] with no-priority.
    req = standup_template.CreateStandupCardRequest(
        actor_role="kai",
        ceremony_date="2026-12-04",
        board="PLT",
        priority="no-priority",
        previous_card_id="PLT-55",
        close_previous_card=False,
    )
    verdict = standup_template.evaluate_create_request(req, policy)
    assert verdict.allowed is True
    assert verdict.violations == ()
    assert verdict.card_spec is not None
    assert verdict.card_spec.title == "[STATUS-STANDUP 2026-12-04] Squad statü toplantısı — cevaplar WIP kartlarına yorum olarak"
    assert verdict.card_spec.board == "PLT"
    assert verdict.card_spec.priority == "no-priority"
    assert "1. Tuttuğum kart:" in verdict.card_spec.body
    assert "2. Son standup'tan beri yaptığım" in verdict.card_spec.body
    assert "3. Sıradaki:" in verdict.card_spec.body
    assert "4. Engel:" in verdict.card_spec.body
    assert "kaneo-read.sh replies" in verdict.card_spec.body
    assert "Decision Needed" in verdict.card_spec.body

    # product-owner is also authorized to open a weekday standup card.
    po_req = standup_template.CreateStandupCardRequest(
        actor_role="product-owner",
        ceremony_date="2026-12-07",  # Monday
        board="PLT",
        priority="no-priority",
    )
    assert standup_template.evaluate_create_request(po_req, policy).allowed is True


def test_standup_template_fails_closed_on_weekend_unauthorized_priority_and_auto_close():
    from orchestrator import config, standup_template

    policy = standup_template.StandupTemplatePolicy.from_env(config.standup_template_env({}))

    # Disabled policy fails closed.
    disabled = standup_template.StandupTemplatePolicy.from_env(
        config.standup_template_env({"CHIEF_STANDUP_TEMPLATE_ENABLED": "false"})
    )
    v_dis = standup_template.evaluate_create_request(
        standup_template.CreateStandupCardRequest("kai", "2026-12-04"), disabled
    )
    assert not v_dis.allowed and v_dis.violations == ("STANDUP_TEMPLATE_DISABLED_FAIL_CLOSED",)

    # Weekend dates (Saturday 2026-12-05, Sunday 2026-12-06) and invalid date format fail closed.
    for bad_date, code in (
        ("2026-12-05", "STANDUP_TEMPLATE_WEEKDAY_ONLY"),
        ("2026-12-06", "STANDUP_TEMPLATE_WEEKDAY_ONLY"),
        ("not-a-date", "STANDUP_TEMPLATE_INVALID_DATE"),
    ):
        v_dt = standup_template.evaluate_create_request(
            standup_template.CreateStandupCardRequest("kai", bad_date), policy
        )
        assert not v_dt.allowed and code in v_dt.violations

    # Unauthorized actor role rejected.
    v_actor = standup_template.evaluate_create_request(
        standup_template.CreateStandupCardRequest("squad-agent", "2026-12-04"), policy
    )
    assert not v_actor.allowed and "STANDUP_TEMPLATE_CREATOR_NOT_AUTHORIZED" in v_actor.violations

    # Wrong board or non-no-priority rejected.
    v_board = standup_template.evaluate_create_request(
        standup_template.CreateStandupCardRequest("kai", "2026-12-04", board="CON", priority="high"),
        policy,
    )
    assert not v_board.allowed
    assert "STANDUP_TEMPLATE_BOARD_MISMATCH" in v_board.violations
    assert "STANDUP_TEMPLATE_PRIORITY_MUST_BE_NO_PRIORITY" in v_board.violations

    # Closing previous day's standup card is forbidden.
    v_close = standup_template.evaluate_create_request(
        standup_template.CreateStandupCardRequest(
            "kai", "2026-12-04", previous_card_id="PLT-55", close_previous_card=True
        ),
        policy,
    )
    assert not v_close.allowed and "STANDUP_TEMPLATE_FORBIDS_CLOSING_PREVIOUS_CARD" in v_close.violations


def test_standup_card_registry_idempotency_and_markdown_hygiene(tmp_path):
    from orchestrator import config, standup_template

    policy = standup_template.StandupTemplatePolicy.from_env(config.standup_template_env({}))
    reg = standup_template.StandupCardRegistry(tmp_path / "standup-cards.json", policy=policy)

    req = standup_template.CreateStandupCardRequest(
        actor_role="kai",
        ceremony_date="2026-12-04",
        board="PLT",
        priority="no-priority",
        previous_card_id="PLT-55",
    )
    first = reg.create_card(req)
    assert first["created"] is True and first["duplicate"] is False
    assert first["title"].startswith("[STATUS-STANDUP 2026-12-04]")

    # Re-running for the same date is idempotent: no duplicate card created.
    second = reg.create_card(req)
    assert second["created"] is False and second["duplicate"] is True
    assert len(reg.list_cards()) == 1

    # Invalid request fails closed without writing to registry.
    bad = reg.create_card(standup_template.CreateStandupCardRequest("squad-agent", "2026-12-05"))
    assert bad["created"] is False and bad["violations"]
    assert len(reg.list_cards()) == 1

    # Markdown validator catches missing sections and PII leaks.
    assert standup_template.validate_standup_template_markdown("# Incomplete\n") != []
    good_md = DOC_PATH.read_text(encoding="utf-8")
    assert any(
        "anonymity" in err
        for err in standup_template.validate_standup_template_markdown(good_md + "\nMail: test@gmail.com\n")
    )
