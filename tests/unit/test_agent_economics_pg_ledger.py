"""RED-first tests: agent-economics routing ledger persisted append-only in VM Postgres, written before agy starts."""

from __future__ import annotations

import json
import pathlib
import subprocess
import uuid

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _decision(**over):
    from orchestrator import model_routing as MR

    d = MR.compute_routing_decision(card_key="PLT-901", family="PLT", role="implementer", band="S3")
    d.update(over)
    return d


@pytest.fixture
def pg_ledger(monkeypatch):
    from orchestrator import agent_economics_ledger as AEL

    schema = f"agent_economics_t{uuid.uuid4().hex[:8]}"
    admin = AEL.PgAgentEconomicsLedger(schema=schema, user=AEL.admin_user())
    admin.ensure_schema()
    admin.grant_writer(schema)
    led = AEL.PgAgentEconomicsLedger(schema=schema)
    led.admin = admin
    yield led
    admin.drop_test_schema()


def test_pg_ledger_migration_is_idempotent_and_append_only(pg_ledger):
    pg_ledger.admin.ensure_schema()
    rec = pg_ledger.append({**_decision(), "workflow_id": "chief-PLT", "attempt_key": "PLT-901:a1"})
    assert rec["inserted"] is True
    rows = pg_ledger.read_all()
    assert len(rows) == 1
    assert rows[0]["card_key"] == "PLT-901" and rows[0]["effort"] and rows[0]["resolved_model"].startswith("gemini-4-")
    assert rows[0]["backfilled"] is False
    for sql in (
        f"update {pg_ledger.schema}.routing_ledger set effort = 'low'",
        f"delete from {pg_ledger.schema}.routing_ledger",
        f"truncate {pg_ledger.schema}.routing_ledger",
    ):
        with pytest.raises(Exception):
            pg_ledger.admin._psql(sql)
        with pytest.raises(Exception, match="permission denied|append-only"):
            pg_ledger._psql(sql)
    assert len(pg_ledger.read_all()) == 1


def test_pg_ledger_append_is_idempotent_per_dispatch(pg_ledger):
    d = {**_decision(), "workflow_id": "chief-PLT", "attempt_key": "PLT-901:a1"}
    assert pg_ledger.append(d)["inserted"] is True
    assert pg_ledger.append(d)["inserted"] is False
    assert len(pg_ledger.read_all()) == 1


def test_pg_ledger_strips_paths_and_prompt_bodies(pg_ledger):
    d = {**_decision(), "workflow_id": "chief-PLT", "attempt_key": "PLT-901:a2",
         "order_path": "/home/someone/orders/x.md", "prompt_text": "secret body"}
    pg_ledger.append(d)
    blob = json.dumps(pg_ledger.read_all())
    assert "/home/" not in blob and "secret body" not in blob and "order_path" not in blob


def test_drop_refuses_production_schema():
    from orchestrator import agent_economics_ledger as AEL

    with pytest.raises(AEL.LedgerError, match="refuse"):
        AEL.PgAgentEconomicsLedger(schema="agent_economics").drop_test_schema()


def test_production_sink_is_postgres_unless_jsonl_test_double(monkeypatch, tmp_path):
    from orchestrator import agent_economics_ledger as AEL
    from orchestrator import model_routing as MR

    monkeypatch.delenv("AGENT_ECONOMICS_LEDGER_BACKEND", raising=False)
    monkeypatch.delenv("AGENT_ECONOMICS_LEDGER_PATH", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("AGENT_ECONOMICS_TEST_SESSION", raising=False)
    assert isinstance(AEL.production_ledger(), AEL.PgAgentEconomicsLedger)
    monkeypatch.setenv("AGENT_ECONOMICS_LEDGER_BACKEND", "jsonl")
    monkeypatch.setenv("AGENT_ECONOMICS_LEDGER_PATH", str(tmp_path / "l.jsonl"))
    assert isinstance(AEL.production_ledger(), MR.AgentEconomicsLedger)


def _vm_cfg(tmp_path):
    order = tmp_path / "order.md"
    order.write_text("ORDERS v2\nCard: PLT-902\nFamily: PLT\nCapabilityTier: high\n", encoding="utf-8")
    cfg = {
        "vm_dispatch": {
            "enabled": True,
            "families": ["PLT"],
            "hold_dir": str(tmp_path / "locks"),
            "state_file": str(tmp_path / "idem.json"),
            "command": ["/bin/true", "{family}", "{order}"],
        },
        "locks": {"enabled": False},
    }
    (tmp_path / "locks").mkdir(exist_ok=True)
    return cfg, order


def test_dispatch_writes_ledger_row_before_agy_starts(tmp_path, monkeypatch, pg_ledger):
    from orchestrator import agent_economics_ledger as AEL
    from orchestrator import vm_dispatch as VMD

    monkeypatch.setattr(AEL, "production_ledger", lambda: pg_ledger)
    cfg, order = _vm_cfg(tmp_path)
    seen = {}

    def runner(cmd, timeout, env=None):
        seen["rows_at_start"] = len(pg_ledger.read_all())
        rp = tmp_path / "res.json"
        rp.write_text(json.dumps({"family": "PLT", "order": str(order), "exit_code": 0, "status": "ok", "conversation_id": "c1", "result": {}}))
        return subprocess.CompletedProcess(cmd, 0, stdout=str(rp), stderr="")

    out = VMD.dispatch_vm_chief_order(cfg, "PLT", str(order), "PLT-902", "PLT-902:a1", None, "", "high", runner=runner)
    assert seen["rows_at_start"] == 1, "ledger row must exist before agy starts"
    row = pg_ledger.read_all()[0]
    assert row["card_key"] == "PLT-902" and row["effort"] == out["effort"]


def test_dispatch_refused_fail_closed_when_ledger_write_fails(tmp_path, monkeypatch):
    from orchestrator import agent_economics_ledger as AEL
    from orchestrator import vm_dispatch as VMD

    class _Down:
        def append(self, rec):
            raise AEL.LedgerError("postgres unreachable")

    monkeypatch.setattr(AEL, "production_ledger", lambda: _Down())
    cfg, order = _vm_cfg(tmp_path)
    calls = []

    def runner(cmd, timeout, env=None):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with pytest.raises(AEL.RoutingLedgerWriteError):
        VMD.dispatch_vm_chief_order(cfg, "PLT", str(order), "PLT-902", "PLT-902:a1", None, "", "high", runner=runner)
    assert calls == [], "agy must not start without a persisted routing record"


def test_ledger_refuses_temporal_and_kaneo_databases():
    from orchestrator import agent_economics_ledger as AEL

    for db in ("temporal", "temporal_visibility", "acc_temporal", "kaneo"):
        with pytest.raises(AEL.LedgerError, match="refuse"):
            AEL.PgAgentEconomicsLedger(db=db)
    led = AEL.PgAgentEconomicsLedger()
    assert led.db == "agent_economics" and led.user == "agent_economics_writer"


def test_backfill_record_keeps_unknown_fields_null_and_marks_backfilled():
    import datetime as dt
    from orchestrator import agent_economics_ledger as AEL

    at = dt.datetime(2026, 12, 28, 5, 35, tzinfo=dt.timezone.utc)
    rec = AEL.backfill_record_from_dispatch(
        workflow_id="chief-DEN", run_id="r1", scheduled_event_id=42, scheduled_at=at,
        activity_input=[{}, "DEN", "/x/order.md", "DEN-130", "DEN-130:abc", None, ""],
        outcome="ok", result={"status": "ok", "card_key": "DEN-130"}, failure_message=None,
        agy_result={"result": {"usage": {"total_tokens": 1234}}},
    )
    n = AEL.normalize_record(rec)
    assert n["backfilled"] is True and n["tokens"] == 1234
    for k in ("model", "resolved_model", "effort", "tier", "thinking_mode", "estimated_cost", "role"):
        assert n[k] is None, k
    assert "/x/" not in json.dumps(n)
    routed = AEL.backfill_record_from_dispatch(
        workflow_id="chief-DEN", run_id="r1", scheduled_event_id=43, scheduled_at=at,
        activity_input=[{}, "DEN", "/x/order.md", "DEN-131", "DEN-131:abc", None, "", "high"],
        outcome="ok",
        result={"status": "ok", "effort": "high", "routing_decision": {
            "model": "role-tier-3", "concrete_model": "gemini-4-neon-high", "effort": "high", "tier": "T3",
            "thinking_mode": "on", "thinking_budget": 8192, "estimated_cost_per_step": 0.01, "role": "implementer"}},
        failure_message=None, agy_result=None,
    )
    m = AEL.normalize_record(routed)
    assert m["resolved_model"] == "gemini-4-neon-high" and m["effort"] == "high" and m["backfilled"] is True
    assert m["cost_basis"] == "routing_table_estimate_per_step" and m["tokens"] is None
    assert m["dispatch_key"] != n["dispatch_key"]


def test_ledger_telemetry_counts_by_family_model_effort_tier():
    from orchestrator import agent_economics_ledger as AEL

    rows = [
        {"family": "PLT", "resolved_model": "gemini-4-neon-xhigh", "effort": "xhigh", "tier": "T4", "escalated": True,
         "debt_escalation": True, "backfilled": True, "event": "routing_decision"},
        {"family": "DEN", "resolved_model": None, "effort": None, "tier": None, "backfilled": False,
         "event": "routing_unrecorded"},
    ]
    text = AEL.render_ledger_telemetry(rows)
    assert "aile(DEN:1, PLT:1)" in text and "efor(bilinmiyor:1, xhigh:1)" in text
    assert "eskalasyon: 1" in text and "borç dispatch: 1" in text
