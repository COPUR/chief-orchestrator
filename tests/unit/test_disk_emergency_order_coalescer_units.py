"""Red-first TDD unit, ChiefFeed dispatch-selection, & Temporal tests for PLT-759:
Agent-host disk emergency: tier 3 cleanup ran (98.6% before -> 95.4% after; runners paused until < 90%).

Closes the dispatch-side gap in `chief_feed.find_next_approved_order_for_family` where dozens of
pre-converted, already-approved `backlog-plt-plt_*.md` disk-emergency orders in `orders/intake/`
continued dispatching into new isolated Git clones even after backlog conversion coalescing (#327).

Trace: PLT-759 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-759
Gherkin: features/backlog/plt_759.feature &
         tests/acceptance/features/plt/759_dispatch_time_disk_emergency_order_coalescing.feature
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_759.feature"
PLT_FEATURE = (
    ROOT / "tests" / "acceptance" / "features" / "plt" / "759_dispatch_time_disk_emergency_order_coalescing.feature"
)
DOC_PATH = ROOT / "docs" / "adoption" / "plt-759-dispatch-disk-emergency-coalescer.md"


def _approve_order(approvals_path: pathlib.Path, order_path: pathlib.Path, card_key: str) -> None:
    data = json.loads(approvals_path.read_text(encoding="utf-8")) if approvals_path.is_file() else {}
    data[card_key] = {"order_sha256": hashlib.sha256(order_path.read_bytes()).hexdigest()}
    approvals_path.write_text(json.dumps(data), encoding="utf-8")


def test_plt_759_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@PLT-759", "@UC-PLT-BACKLOG", "@PLT-FS-BACKLOG", "@PLT-F-759", "@mvp-1", "@regression"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_disk_emergency_dispatch_coalescer_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.disk_emergency_dispatch_coalescer_env({})
    assert defaults["card_id"] == "PLT-759"
    assert defaults["suppress_duplicate_disk_orders"] is True
    assert defaults["disk_order_hold_path"] == ""
    assert defaults["ledger_filename"] == "disk-emergency-dispatch-coalesced.json"

    over = config.disk_emergency_dispatch_coalescer_env(
        {
            "CHIEF_FEED_SUPPRESS_DUPLICATE_DISK_ORDERS": "false",
            "CHIEF_FEED_DISK_ORDER_HOLD_PATH": "var/gc/runner-paused",
            "CHIEF_FEED_DISK_ORDER_LEDGER_NAME": "custom-coalesced.json",
        }
    )
    assert over["suppress_duplicate_disk_orders"] is False
    assert over["disk_order_hold_path"] == "var/gc/runner-paused"
    assert over["ledger_filename"] == "custom-coalesced.json"

    for bad_env in (
        {"CHIEF_FEED_SUPPRESS_DUPLICATE_DISK_ORDERS": "maybe"},
        {"CHIEF_FEED_DISK_ORDER_LEDGER_NAME": "../escape.json"},
        {"CHIEF_FEED_DISK_ORDER_LEDGER_NAME": "/abs/path.json"},
        {"CHIEF_FEED_DISK_ORDER_LEDGER_NAME": "bad/sub.json"},
    ):
        with pytest.raises(config.ConfigError):
            config.disk_emergency_dispatch_coalescer_env(bad_env)


def test_chief_feed_skips_and_coalesces_preapproved_98_6_to_95_4_emergency_orders_and_selects_real_feature_order(
    tmp_path: pathlib.Path,
):
    from orchestrator import chief_feed as CF

    orders = tmp_path / "intake"
    orders.mkdir(parents=True, exist_ok=True)
    dispatched = orders / ".debt-dispatched"
    dispatched.mkdir(parents=True, exist_ok=True)
    approvals = tmp_path / "approvals.json"

    # Prior emergency order PLT-290 already dispatched
    (dispatched / "backlog-plt-plt_290.md").write_text(
        "ORDERS v2\nCard: PLT-290\nFamily: PLT\nBand: S3\n"
        "Scope: Agent-host disk emergency: tier 3 cleanup ran. "
        "Tier 3 emergency cleanup ran on the agent-host. Disk used 95.0% before, 93.7% after. "
        "Runners paused until below 90%.\n",
        encoding="utf-8",
    )

    # Pre-approved duplicate emergency orders sitting in orders/intake/
    o_759 = orders / "backlog-plt-plt_759.md"
    o_759.write_text(
        "ORDERS v2\nCard: PLT-759\nFamily: PLT\nBand: S3\nEffort: low\n"
        "Scope: Agent-host disk emergency: tier 3 cleanup ran. "
        "Tier 3 emergency cleanup ran on the agent-host. Disk used 98.6% before, 95.4% after. "
        "Runners paused until below 90%.\n",
        encoding="utf-8",
    )
    _approve_order(approvals, o_759, "PLT-759")

    o_760 = orders / "backlog-plt-plt_760.md"
    o_760.write_text(
        "ORDERS v2\nCard: PLT-760\nFamily: PLT\nBand: S3\nEffort: low\n"
        "Scope: Agent-host disk emergency: tier 3 cleanup ran. "
        "Tier 3 emergency cleanup ran on the agent-host. Disk used 98.4% before, 95.1% after. "
        "Runners paused until below 90%.\n",
        encoding="utf-8",
    )
    _approve_order(approvals, o_760, "PLT-760")

    # Real approved feature work after them alphabetically
    o_real = orders / "plt-801-real-feature.md"
    o_real.write_text(
        "ORDERS v2\nCard: PLT-801\nFamily: PLT\nBand: S2\nEffort: medium\n"
        "Scope: Add deterministic trace export metric.\n",
        encoding="utf-8",
    )
    _approve_order(approvals, o_real, "PLT-801")

    kw = dict(
        orders_dir=orders,
        approvals_path=approvals,
        seen_card_keys={"PLT-290"},
        order_hold_prefixes=(),
        approval_hold_phrases=(),
        held_cards=(),
        released_cards=(),
    )
    picked = CF.find_next_approved_order_for_family("PLT", **kw)
    assert picked is not None
    assert picked["card_key"] == "PLT-801"

    ledger_path = orders / "disk-emergency-dispatch-coalesced.json"
    assert ledger_path.is_file()
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert ledger["primary_card"] == "PLT-290"
    assert "PLT-759" in ledger["suppressed"]
    assert "PLT-760" in ledger["suppressed"]
    assert ledger["suppressed"]["PLT-759"]["before_pct"] == 98.6
    assert ledger["suppressed"]["PLT-759"]["after_pct"] == 95.4
    assert ledger["suppressed"]["PLT-759"]["resume_below_pct"] == 90.0

    # Idempotent re-evaluation keeps ledger identical
    picked_again = CF.find_next_approved_order_for_family("PLT", **{**kw, "seen_card_keys": {"PLT-290", "PLT-801"}})
    assert picked_again is None
    assert json.loads(ledger_path.read_text(encoding="utf-8")) == ledger

    # Explicit operator release (`released_cards=("PLT-759",)`) overrides suppression
    released_pick = CF.find_next_approved_order_for_family(
        "PLT",
        **{**kw, "seen_card_keys": {"PLT-290", "PLT-801"}, "released_cards": ("PLT-759",)},
    )
    assert released_pick is not None and released_pick["card_key"] == "PLT-759"


def test_temporal_reconciliation_sweep_primary_preservation_fail_closed_parsing_and_dossier(
    tmp_path: pathlib.Path,
):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import config, disk_emergency_order_coalescer as deo

    orders = tmp_path / "batch-intake"
    orders.mkdir(parents=True, exist_ok=True)
    for num, b_pct, a_pct in ((202, 95.0, 93.7), (233, 96.2, 94.8), (759, 98.6, 95.4)):
        (orders / f"backlog-plt-plt_{num}.md").write_text(
            f"ORDERS v2\nCard: PLT-{num}\nFamily: PLT\nBand: S3\n"
            f"Scope: Agent-host disk emergency: tier 3 cleanup ran. "
            f"Tier 3 emergency cleanup ran on the agent-host. Disk used {b_pct:.1f}% before, {a_pct:.1f}% after. "
            f"Runners paused until below 90%.\n",
            encoding="utf-8",
        )

    policy = deo.DispatchCoalescerPolicy.from_env(config.disk_emergency_dispatch_coalescer_env({}))
    audit_path = tmp_path / "coalesce-audit.jsonl"
    coalescer = deo.DiskEmergencyOrderCoalescer(policy=policy, audit_log_path=audit_path)

    async def _run_temporal_reconcile():
        activities = deo.DiskEmergencyOrderCoalesceActivities(coalescer)
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[deo.DiskEmergencyOrderCoalesceWorkflow],
                activities=[activities.reconcile_queued_emergency_orders],
            ):
                first = await asyncio.wait_for(
                    env.client.execute_workflow(
                        deo.DiskEmergencyOrderCoalesceWorkflow.run,
                        {"orders_dir": str(orders), "seen_card_keys": []},
                        id="plt-759-reconcile-1",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                second = await asyncio.wait_for(
                    env.client.execute_workflow(
                        deo.DiskEmergencyOrderCoalesceWorkflow.run,
                        {"orders_dir": str(orders), "seen_card_keys": []},
                        id="plt-759-reconcile-2",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                return first, second

    first, second = asyncio.run(_run_temporal_reconcile())
    assert first["ok"] is True
    assert first["primary_card"] == "PLT-202"
    assert first["suppressed_cards"] == ["PLT-233", "PLT-759"]
    # Primary PLT-202 itself is NOT suppressed when no prior emergency has run
    p202 = orders / "backlog-plt-plt_202.md"
    sup_202, _ = coalescer.should_suppress_order(
        p202,
        p202.read_text(encoding="utf-8"),
        orders_dir=orders,
        seen_card_keys=set(),
        released_cards=set(),
    )
    assert sup_202 is False
    # Idempotent second run
    assert second["primary_card"] == "PLT-202"
    assert second["newly_recorded"] == 0
    assert coalescer.verify_audit_chain() == []

    # Active hold file blocks even primary emergency dispatch
    hold_f = tmp_path / "runner-paused"
    hold_f.write_text("paused\n", encoding="utf-8")
    hold_policy = deo.DispatchCoalescerPolicy.from_env(
        config.disk_emergency_dispatch_coalescer_env({"CHIEF_FEED_DISK_ORDER_HOLD_PATH": str(hold_f)})
    )
    hold_coalescer = deo.DiskEmergencyOrderCoalescer(policy=hold_policy, audit_log_path=audit_path)
    sup_held, info_held = hold_coalescer.should_suppress_order(
        p202,
        p202.read_text(encoding="utf-8"),
        orders_dir=orders,
        seen_card_keys=set(),
        released_cards=set(),
    )
    assert sup_held is True and info_held["reason"] == "disk_hold_active"

    # Malformed percentage telemetry fails closed
    for bad_text in (
        "ORDERS v2\nCard: PLT-999\nScope: Agent-host disk emergency: tier 3 cleanup ran. Missing numbers.\n",
        "ORDERS v2\nCard: PLT-999\nScope: Agent-host disk emergency: tier 3 cleanup ran. Disk used 120.0% before, 95.4% after.\n",
    ):
        with pytest.raises(deo.DiskEmergencyOrderError):
            deo.parse_disk_emergency_order_telemetry(bad_text)

    # Tampered audit chain detected
    lines = audit_path.read_text(encoding="utf-8").splitlines()
    bad_rec = json.loads(lines[0])
    bad_rec["event"] = "tampered"
    audit_path.write_text(json.dumps(bad_rec) + "\n", encoding="utf-8")
    assert coalescer.verify_audit_chain() != []

    # Canonical dossier completeness & strict anonymity
    assert DOC_PATH.is_file(), f"missing canonical PLT-759 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert deo.validate_dispatch_coalescer_dossier_markdown(doc_text) == []
    assert deo.validate_dispatch_coalescer_dossier_markdown("# Incomplete\n") != []
    assert any(
        "anonymity" in err
        for err in deo.validate_dispatch_coalescer_dossier_markdown(doc_text + "\nEmail: leak@gmail.com\n")
    )
