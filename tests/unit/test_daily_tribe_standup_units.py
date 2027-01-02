"""Red-first TDD unit & acceptance tests for PLT-128:
[STATUS-STANDUP 2026-12-09] Squad statü toplantısı — cevaplar WIP kartlarına yorum olarak.

Trace: PLT-128 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-128 / UC-PLT-50 / PLT-FS-08 / PLT-F63
Gherkin: features/backlog/plt_128.feature
"""

from __future__ import annotations

import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_128.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-128-daily-tribe-standup-2026-12-09.md"


def test_plt_128_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_128.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {
        "@PLT-128",
        "@UC-PLT-BACKLOG",
        "@PLT-FS-BACKLOG",
        "@PLT-F-128",
        "@UC-PLT-50",
        "@PLT-FS-08",
        "@PLT-F63",
    } <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_single_loader_daily_tribe_standup_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.daily_tribe_standup_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-128"
    assert defaults["board"] == "PLT"
    assert defaults["expected_mcp_containers"] == 24
    assert defaults["mcp_port_range"] == (7100, 7124)
    assert defaults["assign_role_name"] == "orchestrator-assign"
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/daily-tribe-standup/program-docs-governance/mvp-1/squad-status-ceremony/v01/record-daily-standup"
    )

    over = config.daily_tribe_standup_env(
        {
            "CHIEF_TRIBE_STANDUP_ENABLED": "false",
            "CHIEF_TRIBE_STANDUP_EXPECTED_MCP": "24",
            "CHIEF_TRIBE_STANDUP_BOARD": "PLT",
        }
    )
    assert over["enabled"] is False

    for bad_env in (
        {"CHIEF_TRIBE_STANDUP_ENABLED": "maybe"},
        {"CHIEF_TRIBE_STANDUP_BOARD": "   "},
        {"CHIEF_TRIBE_STANDUP_EXPECTED_MCP": "0"},
        {"CHIEF_TRIBE_STANDUP_EXPECTED_MCP": "abc"},
        {"CHIEF_TRIBE_STANDUP_ASSIGN_ROLE": "   "},
        {"CHIEF_TRIBE_STANDUP_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.daily_tribe_standup_env(bad_env)


def test_standup_4line_wip_routing_2026_12_09_snapshot_and_idempotent_session_store(tmp_path):
    from orchestrator import config, daily_tribe_standup as dts

    policy = dts.DailyTribeStandupPolicy.from_env(config.daily_tribe_standup_env({}))

    # 1. Active squad with WIP card -> routes to wip_card:SEC-2 (Turkish 4-line format).
    sec_reply = dts.SquadStandupReply(
        squad_id="security",
        mcp_identity="kaneo-security",
        standup_card_id="PLT-128",
        wip_card_id="SEC-2",
        line1_card_held="SEC-2 [P0-04] Engage counsel",
        line2_done_since_last="PR #17 (bd433f6) merged",
        line3_next="Await owner evidence ref",
        line4_blocker="External counsel assignment pending owner",
        requests_done_transition=False,
    )
    r_sec = dts.validate_and_route_squad_reply(sec_reply, policy)
    assert r_sec.allowed is True
    assert r_sec.target == "wip_card:SEC-2"

    # 2. Idle squad without WIP card -> routes to standup_card:PLT-128 (English "none" evidence).
    tel_reply = dts.SquadStandupReply(
        squad_id="telemetry",
        mcp_identity="kaneo-telemetry",
        standup_card_id="PLT-128",
        wip_card_id="",
        line1_card_held="none",
        line2_done_since_last="none",
        line3_next="Pick next PLT/TEL card from queue",
        line4_blocker="none",
        requests_done_transition=False,
    )
    r_tel = dts.validate_and_route_squad_reply(tel_reply, policy)
    assert r_tel.allowed is True
    assert r_tel.target == "standup_card:PLT-128"

    # 3. 2026-12-09 Operational Snapshot: 24/24 healthy MCPs, assign-only role, 6/6 ownership checks, PR blockers.
    snap = dts.TribeStandupSnapshot(
        ceremony_date="2026-12-09",
        standup_card_id="PLT-128",
        healthy_mcp_containers=24,
        assign_role_name="orchestrator-assign",
        assign_role_permissions=("task:read", "task:assign"),
        assigned_ownership_checks=(
            ("CON-49", "consent-agent", True),
            ("ELMS-6", "elms-agent", True),
            ("ELMS-57", "elms-agent", True),
            ("PLT-8", "platform-agent", True),
            ("OPF-7", "opf-agent", True),
            ("MSF-8", "msf-agent", True),
        ),
        pr_blockers=(
            dts.PRBlockerRecord("COPUR/EV_PNC_payments#1", "d24a21e5", False, "changes requested", ("ci-approver",), False),
            dts.PRBlockerRecord("COPUR/EV_PnC_Consent_registry#6", "cebb8beb", True, "approved", ("ci-approver PENDING",), False),
            dts.PRBlockerRecord("COPUR/n8n-mcp#28", "87b8fb40", False, "draft", ("do-not-merge",), True),
        ),
    )
    ev = dts.evaluate_tribe_standup_snapshot(snap, policy)
    assert ev.ok is True, f"unexpected snapshot violations: {ev.violations}"
    assert ev.draft_hold_prs == ("COPUR/n8n-mcp#28",)
    assert "2026-12-09" in ev.markdown_digest
    assert "24/24" in ev.markdown_digest
    assert "COPUR/EV_PNC_payments#1" in ev.markdown_digest

    # 4. Idempotent session store: recording same ceremony + replies twice produces zero duplicates!
    store = dts.TribeStandupSessionStore(tmp_path / "standup-sessions.json", policy=policy)
    s1 = store.record_session(snap, (sec_reply, tel_reply))
    assert s1["recorded"] is True and s1["duplicate"] is False
    s2 = store.record_session(snap, (sec_reply, tel_reply))
    assert s2["recorded"] is False and s2["duplicate"] is True
    assert len(store.list_sessions()) == 1
    assert len(store.list_sessions()[0]["replies"]) == 2


def test_negative_incomplete_reply_mcp_spoof_self_done_weekend_unhealthy_mcp_overprivileged_role_and_markdown(tmp_path):
    from orchestrator import config, daily_tribe_standup as dts

    policy = dts.DailyTribeStandupPolicy.from_env(config.daily_tribe_standup_env({}))
    disabled_policy = dts.DailyTribeStandupPolicy.from_env(
        config.daily_tribe_standup_env({"CHIEF_TRIBE_STANDUP_ENABLED": "false"})
    )

    bad_reply = dts.SquadStandupReply(
        squad_id="payments",
        mcp_identity="kaneo-security",  # spoofed MCP identity!
        standup_card_id="PLT-128",
        wip_card_id="PAY-1",
        line1_card_held="",
        line2_done_since_last="",
        line3_next="",
        line4_blocker="",
        requests_done_transition=True,  # forbidden self-Done!
    )
    assert dts.validate_and_route_squad_reply(bad_reply, disabled_policy).violations == (
        "TRIBE_STANDUP_DISABLED_FAIL_CLOSED",
    )
    r_bad = dts.validate_and_route_squad_reply(bad_reply, policy)
    assert not r_bad.allowed
    for code in (
        "STANDUP_MCP_IDENTITY_MISMATCH",
        "STANDUP_INCOMPLETE_4_LINE_REPLY",
        "STANDUP_SELF_DONE_FORBIDDEN",
    ):
        assert any(code in v for v in r_bad.violations), f"missing {code} in {r_bad.violations}"

    # Snapshot negative cases: disabled, weekend date, down MCPs, overprivileged role, failed ownership check.
    bad_snap = dts.TribeStandupSnapshot(
        ceremony_date="2026-12-12",  # Saturday
        standup_card_id="PLT-128",
        healthy_mcp_containers=11,
        assign_role_name="admin-all",
        assign_role_permissions=("task:read", "task:assign", "task:delete"),
        assigned_ownership_checks=(("CON-49", "consent-agent", False),),
        pr_blockers=(),
    )
    assert dts.evaluate_tribe_standup_snapshot(bad_snap, disabled_policy).violations == (
        "TRIBE_STANDUP_DISABLED_FAIL_CLOSED",
    )
    ev_bad = dts.evaluate_tribe_standup_snapshot(bad_snap, policy)
    assert not ev_bad.ok
    for code in (
        "STANDUP_WEEKDAY_ONLY",
        "STANDUP_MCP_CONTAINERS_DEGRADED",
        "STANDUP_ASSIGN_ROLE_OVERPRIVILEGED",
        "STANDUP_OWNERSHIP_CHECK_FAILED",
    ):
        assert any(code in v for v in ev_bad.violations), f"missing {code} in {ev_bad.violations}"

    # Invalid session fails closed without writing partial state to store.
    store = dts.TribeStandupSessionStore(tmp_path / "no-write.json", policy=policy)
    res_store = store.record_session(bad_snap, (bad_reply,))
    assert res_store["recorded"] is False and res_store["violations"]
    assert not (tmp_path / "no-write.json").exists()

    # Canonical PLT-128 dossier completeness & strict anonymity.
    assert DOC_PATH.is_file(), f"missing canonical PLT-128 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert dts.validate_daily_tribe_standup_markdown(doc_text) == []
    assert dts.validate_daily_tribe_standup_markdown("# Incomplete\n") != []
    assert any(
        "anonymity" in err
        for err in dts.validate_daily_tribe_standup_markdown(doc_text + "\nEmail: leak@gmail.com\n")
    )
