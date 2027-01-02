"""Red-first TDD unit & backlog-feed integration tests for PLT-295:
Agent-host disk emergency: tier 3 cleanup ran (97.9% before -> 97.6% after; runners paused until < 90%).

Fixes the live Kaneo backlog conversion cascade in `src/orchestrator/kaneo_backlog.py` where consecutive
automated `"Agent-host disk emergency: tier 3 cleanup ran"` Kaneo notice cards were repeatedly converted
into new `S3` coding dispatch orders while the host disk remained above 90%.

Trace: PLT-295 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-295
Gherkin: features/backlog/plt_295.feature &
         tests/acceptance/features/plt/295_kaneo_backlog_disk_emergency_guard.feature
"""

from __future__ import annotations

import json
import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_295.feature"
PLT_FEATURE = ROOT / "tests" / "acceptance" / "features" / "plt" / "295_kaneo_backlog_disk_emergency_guard.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-295-backlog-disk-emergency-guard.md"


def test_plt_295_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@PLT-295", "@UC-PLT-BACKLOG", "@PLT-FS-BACKLOG", "@PLT-F-295", "@mvp-1", "@regression"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_kaneo_backlog_emergency_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.kaneo_backlog_emergency_env({})
    assert defaults["card_id"] == "PLT-295"
    assert defaults["coalesce_disk_notices"] is True
    assert defaults["respect_disk_hold"] is True
    assert defaults["disk_hold_path"] == ""
    assert defaults["resume_below_pct"] == 90.0

    over = config.kaneo_backlog_emergency_env(
        {
            "CHIEF_BACKLOG_COALESCE_DISK_NOTICES": "false",
            "CHIEF_BACKLOG_RESPECT_DISK_HOLD": "false",
            "CHIEF_BACKLOG_DISK_HOLD_PATH": "var/gc/dispatch-hold",
            "CHIEF_BACKLOG_RESUME_BELOW_PCT": "88.5",
        }
    )
    assert over["coalesce_disk_notices"] is False
    assert over["respect_disk_hold"] is False
    assert over["disk_hold_path"] == "var/gc/dispatch-hold"
    assert over["resume_below_pct"] == 88.5

    for bad_env in (
        {"CHIEF_BACKLOG_COALESCE_DISK_NOTICES": "maybe"},
        {"CHIEF_BACKLOG_RESPECT_DISK_HOLD": "invalid"},
        {"CHIEF_BACKLOG_RESUME_BELOW_PCT": "abc"},
        {"CHIEF_BACKLOG_RESUME_BELOW_PCT": "105.0"},
        {"CHIEF_BACKLOG_RESUME_BELOW_PCT": "10.0"},
    ):
        with pytest.raises(config.ConfigError):
            config.kaneo_backlog_emergency_env(bad_env)


def test_follow_on_97_9_to_97_6_disk_emergency_cards_coalesce_idempotently_while_normal_cards_convert(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, kaneo_backlog as KB

    orders_dir = tmp_path / "intake"
    orders_dir.mkdir(parents=True, exist_ok=True)
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}", encoding="utf-8")

    # Primary emergency order PLT-290 already exists in .debt-dispatched
    dispatched_dir = orders_dir / ".debt-dispatched"
    dispatched_dir.mkdir(parents=True, exist_ok=True)
    (dispatched_dir / "backlog-plt-plt_290.md").write_text(
        "ORDERS v2\n"
        "Card: PLT-290\n"
        "Family: PLT\n"
        "Scope: Agent-host disk emergency: tier 3 cleanup ran. "
        "Tier 3 emergency cleanup ran on the agent-host. Disk used 95.0% before, 93.7% after. "
        "Runners paused until below 90%.\n",
        encoding="utf-8",
    )

    queued_cards = [
        {
            "card_key": "PLT-295",
            "task_id": "g8u0rszs72pnufs7eca59p5p",
            "title": "Agent-host disk emergency: tier 3 cleanup ran",
            "description": (
                "Tier 3 emergency cleanup ran on the agent-host. "
                "Disk used 97.9% before, 97.6% after. Runners paused until below 90%."
            ),
            "priority": "high",
            "status": "to-do",
        },
        {
            "card_key": "PLT-298",
            "task_id": "task298",
            "title": "Agent-host disk emergency: tier 3 cleanup ran",
            "description": (
                "Tier 3 emergency cleanup ran on the agent-host. "
                "Disk used 98.1% before, 97.8% after. Runners paused until below 90%."
            ),
            "priority": "high",
            "status": "to-do",
        },
        {
            "card_key": "PLT-301",
            "task_id": "task301",
            "title": "Add deterministic workflow audit metric test",
            "description": "Standard PLT feature work.",
            "priority": "medium",
            "status": "to-do",
        },
    ]

    em_cfg = config.kaneo_backlog_emergency_env({})
    first = KB.convert_backlog_cards(
        "PLT",
        orders_dir=orders_dir,
        approvals_path=approvals,
        cards=queued_cards,
        emergency_cfg=em_cfg,
    )
    assert first["converted"] == ["PLT-301"]
    assert first["coalesced_duplicates"] == ["PLT-295", "PLT-298"]
    assert not (orders_dir / "backlog-plt-plt_295.md").exists()
    assert not (orders_dir / "backlog-plt-plt_298.md").exists()
    assert (orders_dir / "backlog-plt-plt_301.md").is_file()

    ledger_path = orders_dir / "disk-emergency-coalesced.json"
    assert ledger_path.is_file()
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert ledger["primary_card"] == "PLT-290"
    assert list(ledger["coalesced"].keys()) == ["PLT-295", "PLT-298"]
    assert ledger["coalesced"]["PLT-295"]["before_pct"] == 97.9
    assert ledger["coalesced"]["PLT-295"]["after_pct"] == 97.6
    assert ledger["coalesced"]["PLT-295"]["resume_below_pct"] == 90.0

    # Idempotent re-run does not duplicate ledger entries or create order files
    second = KB.convert_backlog_cards(
        "PLT",
        orders_dir=orders_dir,
        approvals_path=approvals,
        cards=queued_cards,
        emergency_cfg=em_cfg,
    )
    assert second["converted"] == []
    ledger_after = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert ledger_after == ledger


def test_first_emergency_converts_once_active_hold_pauses_conversion_malformed_fails_closed_and_dossier(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, kaneo_backlog as KB

    # 1. When NO prior emergency order exists, the first card converts once and the second in the same batch coalesces!
    fresh_orders = tmp_path / "fresh-intake"
    fresh_orders.mkdir(parents=True, exist_ok=True)
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}", encoding="utf-8")

    two_emergencies = [
        {
            "card_key": "PLT-290",
            "task_id": "t290",
            "title": "Agent-host disk emergency: tier 3 cleanup ran",
            "description": "Tier 3 emergency cleanup ran on the agent-host. Disk used 95.0% before, 93.7% after. Runners paused until below 90%.",
            "priority": "high",
            "status": "to-do",
        },
        {
            "card_key": "PLT-295",
            "task_id": "t295",
            "title": "Agent-host disk emergency: tier 3 cleanup ran",
            "description": "Tier 3 emergency cleanup ran on the agent-host. Disk used 97.9% before, 97.6% after. Runners paused until below 90%.",
            "priority": "high",
            "status": "to-do",
        },
    ]
    res_batch = KB.convert_backlog_cards(
        "PLT",
        orders_dir=fresh_orders,
        approvals_path=approvals,
        cards=two_emergencies,
        emergency_cfg=config.kaneo_backlog_emergency_env({}),
    )
    assert res_batch["converted"] == ["PLT-290"]
    assert res_batch["coalesced_duplicates"] == ["PLT-295"]
    assert (fresh_orders / "backlog-plt-plt_290.md").is_file()
    assert not (fresh_orders / "backlog-plt-plt_295.md").exists()

    # 2. Active Tier 3 disk-hold file halts ALL backlog conversion cleanly
    hold_file = tmp_path / "dispatch-hold"
    hold_file.write_text("paused\n", encoding="utf-8")
    held_orders = tmp_path / "held-intake"
    held_orders.mkdir(parents=True, exist_ok=True)
    hold_cfg = config.kaneo_backlog_emergency_env({"CHIEF_BACKLOG_DISK_HOLD_PATH": str(hold_file)})
    res_held = KB.convert_backlog_cards(
        "PLT",
        orders_dir=held_orders,
        approvals_path=approvals,
        cards=two_emergencies,
        emergency_cfg=hold_cfg,
    )
    assert res_held["status"] == "paused_disk_emergency"
    assert res_held["converted"] == []
    assert list(held_orders.glob("*.md")) == []

    # 3. Telemetry parser fails closed on malformed or out-of-range percentages (>100%)
    for bad_card in (
        {
            "title": "Agent-host disk emergency: tier 3 cleanup ran",
            "description": "Unparseable emergency body without percentages",
        },
        {
            "title": "Agent-host disk emergency: tier 3 cleanup ran",
            "description": "Tier 3 emergency cleanup ran on the agent-host. Disk used 145.0% before, 97.6% after. Runners paused until below 90%.",
        },
    ):
        with pytest.raises(KB.DiskEmergencyNoticeError):
            KB.parse_disk_emergency_notice(bad_card)

    # 4. RED quota band + list_family_queued_cards mock transport coverage for kaneo_backlog >= 85%
    red_res = KB.convert_backlog_cards(
        "PLT",
        orders_dir=fresh_orders,
        approvals_path=approvals,
        cards=[],
        quota_band="RED",
        emergency_cfg=config.kaneo_backlog_emergency_env({}),
    )
    assert red_res["converted"] == []
    assert KB.convert_backlog_cards("UNKNOWN_FAM", orders_dir=fresh_orders, approvals_path=approvals, cards=[])["status"] == "no_repo_mapping"
    assert KB.score_card_band("[DOCS] Update README pointer", "Short doc fix")[0] == "S1"
    assert KB.score_card_band("Add field mapping", "Normal feature")[0] == "S2"
    assert KB.feed_task_queue("ORCH") == "chief-plt"
    assert KB.feed_task_queue("PLT") == "chief-plt"
    assert KB.is_delegated("ORCH") is True and KB.is_delegated("PLT") is False

    def fake_kaneo_transport(method: str, url: str, body: object, headers: dict) -> tuple[int, dict]:
        _ = (method, url, body, headers)
        return (
            200,
            {
                "data": {
                    "columns": [
                        {
                            "tasks": [
                                {
                                    "id": "tid-1",
                                    "number": 295,
                                    "title": "Agent-host disk emergency: tier 3 cleanup ran",
                                    "description": "Tier 3 emergency cleanup ran on the agent-host. Disk used 97.9% before, 97.6% after. Runners paused until below 90%.",
                                    "priority": "high",
                                    "status": "to-do",
                                    "labels": [],
                                }
                            ]
                        }
                    ],
                    "plannedTasks": [],
                },
                "pagination": {"totalPages": 1},
            },
        )

    listed = KB.list_family_queued_cards(
        "PLT",
        env_cfg={
            "kaneo_project_map": {"PLT": "proj-plt"},
            "kaneo_api_key": "placeholder-kaneo-key",
            "kaneo_base_url": "http://kaneo.invalid",
        },
        transport=fake_kaneo_transport,
    )
    assert len(listed) == 1 and listed[0]["card_key"] == "PLT-295"

    # 5. Canonical dossier completeness & strict anonymity
    assert DOC_PATH.is_file(), f"missing canonical PLT-295 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert KB.validate_backlog_emergency_dossier_markdown(doc_text) == []
    assert KB.validate_backlog_emergency_dossier_markdown("# Incomplete\n") != []
    assert any(
        "anonymity" in err
        for err in KB.validate_backlog_emergency_dossier_markdown(doc_text + "\nEmail: leak@gmail.com\n")
    )
