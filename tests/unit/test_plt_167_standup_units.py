"""Red-first TDD unit & acceptance tests for PLT-167:
[STATUS-STANDUP 2026-12-25] EV PnC Tribe statü — cevaplar WIP kartlarına yorum olarak.

Trace: PLT-167 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-167
Gherkin: features/backlog/plt_167.feature
"""

from __future__ import annotations

import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "plt_167.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-167-ev-pnc-tribe-standup-2026-12-25.md"


def test_plt_167_gherkin_feature_parses_without_boilerplate():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/plt_167.feature missing"
    raw = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@PLT-167", "@UC-PLT-BACKLOG", "@PLT-FS-BACKLOG", "@PLT-F-167"} <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw
    assert "handles that input" not in raw


def test_plt_167_2026_12_25_ev_pnc_tribe_standup_routing_snapshot_and_idempotency(tmp_path):
    from orchestrator import config, daily_tribe_standup as dts

    policy = dts.DailyTribeStandupPolicy.from_env(config.daily_tribe_standup_env({}))

    # Active squad holding WIP card -> routes to wip_card:CON-52
    active_reply = dts.SquadStandupReply(
        squad_id="consent",
        mcp_identity="kaneo-consent",
        standup_card_id="PLT-167",
        wip_card_id="CON-52",
        line1_card_held="CON-52",
        line2_done_since_last="COPUR/EV_PnC_Consent_registry#12 (a1b2c3d4)",
        line3_next="Complete review comments and verify CI",
        line4_blocker="yok",
        requests_done_transition=False,
    )
    r_active = dts.validate_and_route_squad_reply(active_reply, policy)
    assert r_active.allowed is True
    assert r_active.target == "wip_card:CON-52"

    # Idle squad without WIP card -> routes to standup_card:PLT-167 with "bulunamadı" / "yok"
    idle_reply = dts.SquadStandupReply(
        squad_id="telemetry",
        mcp_identity="kaneo-telemetry",
        standup_card_id="PLT-167",
        wip_card_id="",
        line1_card_held="yok",
        line2_done_since_last="bulunamadı",
        line3_next="Pick next queued EV PnC Tribe card",
        line4_blocker="yok",
        requests_done_transition=False,
    )
    r_idle = dts.validate_and_route_squad_reply(idle_reply, policy)
    assert r_idle.allowed is True
    assert r_idle.target == "standup_card:PLT-167"

    snap = dts.TribeStandupSnapshot(
        ceremony_date="2026-12-25",  # Friday
        standup_card_id="PLT-167",
        healthy_mcp_containers=24,
        assign_role_name="orchestrator-assign",
        assign_role_permissions=("task:read", "task:assign"),
        assigned_ownership_checks=(("CON-52", "consent-agent", True),),
        pr_blockers=(),
    )
    ev = dts.evaluate_tribe_standup_snapshot(snap, policy)
    assert ev.ok is True, f"unexpected violations: {ev.violations}"
    assert "2026-12-25" in ev.markdown_digest
    assert "PLT-167" in ev.markdown_digest

    store = dts.TribeStandupSessionStore(tmp_path / "plt-167-sessions.json", policy=policy)
    first = store.record_session(snap, (active_reply, idle_reply))
    assert first["recorded"] is True and first["duplicate"] is False
    second = store.record_session(snap, (active_reply, idle_reply))
    assert second["recorded"] is False and second["duplicate"] is True
    assert len(store.list_sessions()) == 1


def test_plt_167_negative_fail_closed_and_canonical_dossier_anonymity(tmp_path):
    from orchestrator import config, daily_tribe_standup as dts

    policy = dts.DailyTribeStandupPolicy.from_env(config.daily_tribe_standup_env({}))

    bad_reply = dts.SquadStandupReply(
        squad_id="consent",
        mcp_identity="kaneo-telemetry",
        standup_card_id="PLT-167",
        wip_card_id="CON-52",
        line1_card_held="CON-52",
        line2_done_since_last="",
        line3_next="next",
        line4_blocker="yok",
        requests_done_transition=True,
    )
    verdict = dts.validate_and_route_squad_reply(bad_reply, policy)
    assert verdict.allowed is False
    assert any("STANDUP_MCP_IDENTITY_MISMATCH" in v for v in verdict.violations)
    assert "STANDUP_INCOMPLETE_4_LINE_REPLY" in verdict.violations
    assert "STANDUP_SELF_DONE_FORBIDDEN" in verdict.violations

    weekend_snap = dts.TribeStandupSnapshot(
        ceremony_date="2026-12-26",  # Saturday
        standup_card_id="PLT-167",
        healthy_mcp_containers=24,
        assign_role_name="orchestrator-assign",
        assign_role_permissions=("task:read", "task:assign"),
        assigned_ownership_checks=(),
        pr_blockers=(),
    )
    store = dts.TribeStandupSessionStore(tmp_path / "no-write.json", policy=policy)
    res = store.record_session(weekend_snap, (bad_reply,))
    assert res["recorded"] is False and res["violations"]
    assert not (tmp_path / "no-write.json").exists()

    assert DOC_PATH.is_file(), f"missing canonical PLT-167 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert (
        dts.validate_tribe_standup_ceremony_markdown(
            doc_text,
            card_id="PLT-167",
            ceremony_date="2026-12-25",
        )
        == []
    )
    assert (
        dts.validate_tribe_standup_ceremony_markdown(
            "# Incomplete\n",
            card_id="PLT-167",
            ceremony_date="2026-12-25",
        )
        != []
    )
    assert any(
        "anonymity" in err
        for err in dts.validate_tribe_standup_ceremony_markdown(
            doc_text + "\nEmail: leak@gmail.com\n",
            card_id="PLT-167",
            ceremony_date="2026-12-25",
        )
    )
