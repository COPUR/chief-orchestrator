"""Regression tests: live Gate A envelope/starvation, legacy chief routing, and replayed feed orders."""
from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest


def test_gate_a_parses_agy_response_envelope_and_fails_closed():
    from orchestrator import gate_a_adapters as GA

    fence = chr(96) * 3
    ok = {"conversation_id": "c", "status": "SUCCESS", "response": fence + 'json\n{"gaps": []}\n' + fence}
    assert GA._parse_provider_json_verdict(json.dumps(ok)) == {"gaps": []}
    gap = {**ok, "response": '{"gaps": ["missing negative scenario"]}'}
    assert GA._parse_provider_json_verdict(json.dumps(gap)) == {"gaps": ["missing negative scenario"]}
    structured = {**ok, "response": "done", "structured_output": {"fixed": True}}
    assert GA._parse_provider_json_verdict(json.dumps(structured)) == {"fixed": True}
    prefixed = {**ok, "response": 'Review complete.\n{"gaps": ["missing scope"]}'}
    assert GA._parse_provider_json_verdict(json.dumps(prefixed)) == {"gaps": ["missing scope"]}
    with pytest.raises(ValueError):
        GA._parse_provider_json_verdict(json.dumps({**ok, "response": "not a verdict"}))
    with pytest.raises(ValueError):
        GA._parse_provider_json_verdict(json.dumps({**ok, "status": "ERROR"}))


def test_existing_chief_workflow_forwards_routing_and_recovers_new_cards(monkeypatch):
    from orchestrator import model_routing as MR
    from orchestrator import workflows as W

    routing = MR.compute_routing_decision(
        card_key="OPF-87", family="OPF", role="implementer", band="S3", debt_ids=["DEBT-OPF-1"]
    )
    calls = []

    async def fake_act(fn, *args, **kw):
        calls.append((args, kw))
        return {"status": "ok", "card_key": args[3]}

    memo = {}
    # First card is historical (legacy); the second starts after the upgrade.

    def patched(pid, **kw):
        if pid not in memo:
            memo[pid] = len(calls) > 0
        return memo[pid]

    monkeypatch.setattr(W, "act", fake_act)
    monkeypatch.setattr(W.workflow, "in_workflow", lambda: True)
    monkeypatch.setattr(W.workflow, "patched", patched)
    wf = W.ChiefWorkflow()
    wf._vm_cfg = {"vm_dispatch": {"enabled": True}}
    wf.running = 3
    base = {"task_id": "t", "order_path": "/tmp/o.md", "capability_tier": "xhigh", "routing_decision": routing}

    async def run():
        await wf._run_card({**base, "card_key": "OPF-1"}, "OPF")
        await wf._run_card({**base, "card_key": "OPF-87"}, "OPF")
        await wf._run_card({"card_key": "OPF-3", "order_path": "/tmp/o.md"}, "OPF")

    asyncio.run(run())
    assert "retry_policy" not in calls[0][1]
    for args, _ in calls[:2]:
        assert args[0]["vm_dispatch"].get("routing_decision") == routing
    assert calls[1][1]["retry_policy"].maximum_attempts == 1
    assert calls[2][1]["retry_policy"].maximum_attempts == 1
    assert "routing_decision" not in calls[2][0][0]["vm_dispatch"]


def _write_order(intake, name, card, family="DEN", repo="COPUR/daily-ev-news-agent", suffix=""):
    p = intake / name
    p.write_text(f"ORDERS v2\nCard: {card}\nFamily: {family}\nRepository: {repo}\n{suffix}", encoding="utf-8")
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_gate_a_watcher_is_nonblocking_and_records_blocked_reviews(tmp_path, monkeypatch):
    from temporalio.client import WorkflowExecutionStatus
    from temporalio.service import RPCError, RPCStatusCode

    from orchestrator import config as C
    from orchestrator import debt_escalation as DE
    from orchestrator import gate_a_worker as GW

    intake = tmp_path / "intake"
    intake.mkdir()
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}", encoding="utf-8")
    verdicts = tmp_path / "verdicts.json"
    debt = DE.DebtLedgerStore(tmp_path / "debt.jsonl")

    (tmp_path / "cfg.yaml").write_text("{}", encoding="utf-8")
    first = _write_order(intake, "a-den-137.md", "DEN-137")
    blocked = _write_order(intake, "b-den-138.md", "DEN-138")

    base = C.chief_feed_env()
    monkeypatch.setattr(C, "chief_feed_env", lambda *a, **k: {**base, "gate_a_verdicts_path": str(verdicts)})
    monkeypatch.setattr(DE, "open_debt_store", lambda *a, **k: debt)

    monkeypatch.setattr(GW, "load_roles_config_from_yaml", lambda *_: {})
    legacy = _write_order(intake, "d-den-139.md", "DEN-139")
    flows = {
        blocked: ("COMPLETED", {"card_key": "DEN-138", "status": "REFUSED", "gaps": ["missing negative scenario"]}),
        legacy: ("COMPLETED", {"card_key": "DEN-139", "status": "BLOCKED", "gaps": ["generic gherkin"]}),
    }
    started = []

    class Client:
        def get_workflow_handle(self, wid, run_id=None, **kw):
            class H:
                async def describe(self_inner):
                    if wid not in flows:
                        raise RPCError("not found", RPCStatusCode.NOT_FOUND, b"")
                    return SimpleNamespace(status=getattr(WorkflowExecutionStatus, flows[wid][0]), run_id="run-" + wid[:6])

                async def result(self_inner):
                    return flows[wid][1]
            return H()

        async def execute_workflow(self, *a, **kw):
            await asyncio.sleep(3600)

        async def start_workflow(self, wf, inp, *, id, task_queue, **kw):
            started.append(inp.draft.card_key)
            flows[id] = ("RUNNING", None)
            return object()

    async def run():
        stop = asyncio.Event()
        task = asyncio.create_task(GW.watch_intake(
            Client(), intake_dir=intake, approvals_path=approvals, config_path=tmp_path / "cfg.yaml",
            quarantine_path=tmp_path / "q.json", poll_interval_s=0.01, stop_event=stop,
        ))
        try:
            await asyncio.sleep(0.08)
            _write_order(intake, "c-opf-87.md", "OPF-87", "OPF", "COPUR/OPF_Agentive_Platform_V4")
            await asyncio.sleep(0.08)
            # A refined order rewritten in place must also be reviewed.
            _write_order(intake, "b-den-138.md", "DEN-138", suffix="RefinedGaps: missing negative scenario\n")
            await asyncio.sleep(0.08)
        finally:
            stop.set()
            try:
                await asyncio.wait_for(task, 0.5)
            except asyncio.TimeoutError:
                task.cancel()

    asyncio.run(run())
    assert sorted(started) == ["DEN-137", "DEN-138", "DEN-139", "OPF-87"]
    assert started.count("DEN-137") == 1
    assert first in flows
    rec = json.loads(verdicts.read_text(encoding="utf-8"))[blocked]
    assert rec["status"] == "REFUSED"
    assert rec["gaps"] == ["missing negative scenario"]
    assert json.loads(verdicts.read_text(encoding="utf-8"))[legacy]["status"] == "REVIEW_RETRY_NONBLOCKING"
    assert len(debt.open_debt_for(family="DEN")) == 1


def test_gate_a_activity_persists_rejection_when_runtime_enabled(tmp_path, monkeypatch):
    from orchestrator import config as C
    from orchestrator import debt_escalation as DE
    from orchestrator import gate_a_automation as GA

    verdicts = tmp_path / "gate-a-verdicts.json"
    debt = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    base = C.chief_feed_env()
    monkeypatch.setattr(C, "chief_feed_env", lambda *a, **k: {**base, "gate_a_verdicts_path": str(verdicts)})
    monkeypatch.setattr(DE, "open_debt_store", lambda *a, **k: debt)
    draft = GA.CardDraft(
        card_key="DEN-137", family="DEN", target_repo="COPUR/daily-ev-news-agent",
        order_sha256="a" * 64, feature_path="", aidlc_required=False, aidlc_evidence_present=False,
    )

    async def fake_execute(inp, **kw):
        return {"card_key": inp.draft.card_key, "status": "BLOCKED", "gaps": ["provider_invalid_json"], "subagent_actions": []}

    monkeypatch.setattr(GA, "execute_gate_a", fake_execute)
    monkeypatch.setattr(GA, "_RUNTIME_HOOKS", {**GA._RUNTIME_HOOKS, "persist_verdicts": True})
    res = asyncio.run(GA.run_gate_a_activity(GA.GateAChecklistInput(draft=draft, roles=None)))
    assert res["status"] == "BLOCKED"
    assert json.loads(verdicts.read_text(encoding="utf-8"))["a" * 64]["status"] == "BLOCKED"
    assert len(debt.open_debt_for(family="DEN")) == 1


def test_feed_skips_previously_executed_attempts(tmp_path, monkeypatch):
    from orchestrator import chief_feed as cf
    from orchestrator import config as cfg_mod

    orders = tmp_path / "orders"
    orders.mkdir()
    holds = tmp_path / "locks"
    holds.mkdir()
    approvals = {}
    executed = {}
    for i in range(60):
        card = f"PLT-{1000 + i}"
        sha = _write_order(orders, f"a-{card.lower()}.md", card, "PLT", "COPUR/chief-orchestrator", "Band: S3\n")
        approvals[card] = {"order_sha256": sha}
        executed[f"{card}:{sha[:12]}"] = {"status": "ok", "card_key": card}
    sha = _write_order(orders, "z-plt-999.md", "PLT-999", "PLT", "COPUR/chief-orchestrator", "Band: S3\n")
    approvals["PLT-999"] = {"order_sha256": sha}
    app = tmp_path / "approvals.json"
    app.write_text(json.dumps(approvals), encoding="utf-8")
    state = tmp_path / "idempotency.json"
    state.write_text(json.dumps(executed), encoding="utf-8")

    base = cfg_mod.chief_feed_env()
    monkeypatch.setattr(cfg_mod, "chief_feed_env", lambda *a, **k: {
        **base, "orders_dir": str(orders), "approvals_path": str(app),
        "hold_dir": str(holds), "ledger_path": str(holds / "ledger.json"),
    })
    monkeypatch.setattr(cfg_mod, "cfg", lambda *a, **k: {"vm_dispatch": {"enabled": True, "state_file": str(state)}})
    monkeypatch.setattr(cf, "_read_open_debts", lambda *a, **k: [])

    nxt = asyncio.run(cf.chief_feed_next_approved_order("PLT", board_seen_card_keys=[], board_seen_attempt_keys=[]))
    assert nxt is not None and nxt["card_key"] == "PLT-999"
