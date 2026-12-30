"""Live routing writes always store a concrete model and escalation flags; backfilled history is labeled only."""
from __future__ import annotations

import json
import pathlib
import subprocess
import uuid

import pytest


@pytest.fixture
def pg(monkeypatch):
    from orchestrator import agent_economics_ledger as AEL

    schema = f"agent_economics_t{uuid.uuid4().hex[:8]}"
    admin = AEL.PgAgentEconomicsLedger(schema=schema, user=AEL.admin_user())
    admin.ensure_schema()
    admin.grant_writer(schema)
    led = AEL.PgAgentEconomicsLedger(schema=schema)
    led.admin = admin
    monkeypatch.setattr(AEL, "production_ledger", lambda: led)
    yield led
    admin.drop_test_schema()


def legacy(debt=False):
    from orchestrator import model_routing as MR

    d = MR.compute_routing_decision(
        card_key="PLT-960", family="PLT", role="implementer", band="S2",
        debt_ids=["DEBT-PLT-1"] if debt else None,
    )
    for k in ("concrete_model", "resolved_model", "escalated", "debt_escalation", "debt_ids", "tier_uplift"):
        d.pop(k, None)
    return d


@pytest.mark.parametrize("debt", [False, True])
def test_live_write_recovers_legacy_model_and_flags_from_recorded_evidence(pg, debt):
    from orchestrator import agent_economics_ledger as AEL

    AEL.record_dispatch_routing(legacy(debt), workflow_id="chief-PLT", attempt_key="a1")
    row = pg.read_all()[0]
    assert row["resolved_model"].startswith(("gemini-4-neon-", "gemini-4-carbon-"))
    assert row["debt_escalation"] is debt
    assert row["escalated"] is debt
    assert row["backfilled"] is False


def test_live_write_refuses_when_flags_cannot_be_derived(pg):
    from orchestrator import agent_economics_ledger as AEL

    d = legacy()
    d["rationale"] = "manual legacy decision"
    with pytest.raises(AEL.RoutingLedgerWriteError, match="escalated"):
        AEL.record_dispatch_routing(d, workflow_id="chief-PLT", attempt_key="a2")
    assert pg.read_all() == []


@pytest.mark.parametrize("bad", [None, "", "unknown", "not_dispatched"])
def test_live_write_refuses_unknown_model(pg, bad):
    from orchestrator import agent_economics_ledger as AEL
    from orchestrator import model_routing as MR

    d = MR.compute_routing_decision(card_key="PLT-961", family="PLT", role="implementer", band="S2")
    d["model"] = bad
    d["concrete_model"] = bad
    with pytest.raises(AEL.RoutingLedgerWriteError):
        AEL.record_dispatch_routing(d, workflow_id="chief-PLT", attempt_key="a3")
    assert pg.read_all() == []


def test_dispatch_refuses_incomplete_legacy_decision_before_agy(tmp_path, pg):
    from orchestrator import model_routing as MR
    from orchestrator import vm_dispatch as VMD
    from tests.unit.test_agent_economics_pg_ledger import _vm_cfg

    cfg, order = _vm_cfg(tmp_path)
    d = legacy()
    d["card_key"] = "PLT-902"
    d["rationale"] = "manual legacy decision"
    started = []

    def runner(cmd, timeout, env=None):
        started.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with pytest.raises(MR.InvalidRoutingAttributeError):
        VMD.dispatch_vm_chief_order(cfg, "PLT", str(order), "PLT-902", "PLT-902:a1", None, "", "high",
                                    runner=runner, routing_decision=d)
    assert started == []


def test_routing_activity_rescores_band_and_keeps_card_debt(tmp_path):
    from orchestrator import agent_economics_ledger as AEL

    order = tmp_path / "order.md"
    order.write_text("ORDERS v2\nCard: PLT-962\nBand: S3\n\nScope: test\n", encoding="utf-8")
    d = AEL.resolve_dispatch_routing({"family": "PLT", "card_key": "PLT-962", "order_path": str(order)})
    assert d["band"] == "S3" and d["resolved_model"].startswith("gemini-4-")
    assert d["escalated"] is False and d["debt_escalation"] is False

    debt = AEL.resolve_dispatch_routing({
        "family": "PLT", "card_key": "PLT-963", "capability_tier": "medium", "debt_ids": ["DEBT-PLT-2"],
    })
    assert debt["debt_escalation"] is True and debt["escalated"] is True
    assert debt["debt_ids"] == ["DEBT-PLT-2"]


def test_refusal_is_explicitly_not_dispatched(pg):
    from orchestrator import agent_economics_ledger as AEL

    AEL.record_dispatch_routing(
        {"card_key": "PLT-964", "event": "routing_refused", "status": "refused", "reason": "no scored band"},
        workflow_id="chief-PLT", family="PLT", attempt_key="a4",
    )
    row = pg.read_all()[0]
    assert row["model"] == row["resolved_model"] == "not_dispatched"
    assert row["status"] == "refused" and row["effort"] is None
    assert row["escalated"] is False and row["debt_escalation"] is False


def test_database_rejects_incomplete_live_rows_and_labels_unchanged_backfill(pg):
    import datetime as dt
    from orchestrator import agent_economics_ledger as AEL

    with pytest.raises(AEL.RoutingLedgerWriteError, match="routing_ledger_live_complete"):
        pg.append({"dispatch_key": "bad-live", "card_key": "PLT-965", "event": "routing_decision"})

    at = dt.datetime(2026, 12, 28, 5, 35, tzinfo=dt.timezone.utc)
    none = AEL.backfill_record_from_dispatch(
        workflow_id="chief-PLT", run_id="r1", scheduled_event_id=1, scheduled_at=at,
        activity_input=[{}, "PLT", "/x/order.md", "PLT-186", "PLT-186:a", None, ""],
        outcome="ok", result={"status": "ok"}, failure_message=None, agy_result=None,
    )
    partial = legacy()
    old = {
        **partial, "dispatch_key": "old-partial", "backfilled": True, "event": "routing_decision",
        "backfill_source": "workflow_history",
    }
    pg.append(none)
    pg.append(old)
    before = pg.read_all()
    pg.admin.ensure_schema()
    after = pg.read_all()
    assert before == after
    labels = pg._psql(f"select record_label from {pg.schema}.routing_ledger_labeled order by id;").split()
    assert labels == ["historical_backfill_no_routing_record", "historical_backfill_legacy_partial_routing"]
    assert all(r["resolved_model"] is None and r["escalated"] is None for r in after)
    text = AEL.render_ledger_telemetry(after)
    assert "Geçmiş geri doldurma: 2" in text
    perms = pg.admin._psql(
        f"select has_table_privilege('agent_economics_writer','{pg.schema}.routing_ledger','UPDATE'),"
        f"has_table_privilege('agent_economics_writer','{pg.schema}.routing_ledger','DELETE');"
    ).strip()
    assert perms.split("\x1f") == ["f", "f"]


def test_production_migration_contains_same_live_constraint_and_view():
    from orchestrator import agent_economics_ledger as AEL

    root = pathlib.Path(__file__).resolve().parents[2]
    out = subprocess.run(
        ["bash", str(root / "deploy/vm/agent-economics/migrate.sh"), "--print-sql"],
        check=True, capture_output=True, text=True,
    ).stdout
    assert AEL.labeled_view_sql("agent_economics").strip() in out
