"""Prioritized stalled backlog goes first without relaxing quota or effort floors."""
from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
from datetime import timedelta

import pytest
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from orchestrator import chief_feed as CF
from orchestrator import quota_governor as QG
from orchestrator import quota_pace as QP
from orchestrator import workflows as W

REAL_PRIORITY_MAP = QP._priority_order_map

PRIORITY = {"family": "PLT", "card_key": "PLT-754", "tier": "T2"}


class StoreInner:
    def __init__(self, tokens, priority):
        self.tokens = tokens
        self.priority = priority
        self.sql = []

    def _psql(self, sql, **kw):
        self.sql.append(sql)
        if "DISTINCT ON (upper(e.card_key))" in sql:
            return json.dumps(self.priority)
        if "json_build_object" in sql:
            return json.dumps([
                {"family": "XBF", "admitted_rank": 1, "requested_rank": 1, "seen_age_s": 0,
                 "cost": 0.05, "budget_refused": False, "tier": "T2"},
                {"family": "PLT", "admitted_rank": 2, "requested_rank": 2, "seen_age_s": 0,
                 "cost": 0.26, "budget_refused": True, "tier": "T2"},
            ])+ chr(10) + str(self.tokens)
        return str(self.tokens) if sql.count("SELECT tokens FROM") else "1"


def make_store(monkeypatch, tokens=0.01, priority=True, running=0):
    monkeypatch.setattr(QP.PgPaceStore, "schema", property(lambda self: "agent_economics_ttest"))
    monkeypatch.setattr(QP, "_priority_order_map", lambda: {"PLT-754": "00-p0-stalled-17-plt-754.md"})
    cal = {"tier_cost_pct": {"T1": 0.75, "T2": 0.26}, "concurrency_cap": 1}
    monkeypatch.setattr(QP, "_current_calibration", lambda: cal)
    monkeypatch.setattr(QP.QB, "count_running_agy_by_tier", lambda: {"T1": running, "T2": 0, "T3": 0, "T4": 0})
    st = QP.PgPaceStore.__new__(QP.PgPaceStore)
    st.inner = StoreInner(tokens, [PRIORITY] if priority else [])
    return st


def admit(st, family="PLT", card="PLT-754", tier="T2", cost=0.26, consume=True):
    return st.admit(family=family, card_key=card, tier=tier, cost=cost, pace=0.44, burn=1.0, consume=consume)


@pytest.mark.parametrize("tokens,reason", [(0.01, "pace_minimum_progress"), (0.30, "pace_admitted")])
def test_priority_card_gets_next_turn(monkeypatch, tokens, reason):
    st = make_store(monkeypatch, tokens=tokens)
    v = admit(st)
    assert v["admit"] and v["reason"] == reason
    assert any(f"tokens = GREATEST(-0.22, tokens - {0.26})" in sql for sql in st.inner.sql)


@pytest.mark.parametrize("family,card", [("XBF", "XBF-16"), ("PLT", "PLT-20")])
@pytest.mark.parametrize("consume", [False, True])
def test_ordinary_cards_wait_for_priority_card(monkeypatch, family, card, consume):
    st = make_store(monkeypatch, tokens=0.30)
    v = admit(st, family=family, card=card, cost=0.05, consume=consume)
    assert not v["admit"] and v["wait"]
    assert v["reason"] == "pace_priority_wait:PLT-754"
    assert not any("WITH debit" in sql for sql in st.inner.sql)


def test_priority_does_not_bypass_negative_bucket(monkeypatch):
    st = make_store(monkeypatch, tokens=-0.01)
    v = admit(st)
    assert not v["admit"]
    assert v["reason"].startswith(("pace_bucket:", "pace_trickle_cooldown:"))
    assert not any("WITH debit" in sql for sql in st.inner.sql)


def test_priority_does_not_bypass_concurrency_and_keeps_wait_recorded(monkeypatch):
    st = make_store(monkeypatch, tokens=0.30, running=1)
    from orchestrator import quota_calibration as QC
    monkeypatch.setattr(QC, "latest_calibration", lambda: {"concurrency_cap": 1})
    monkeypatch.setattr(QG, "get_current_quota_state", lambda: {"band": "RED", "pace_target_pct_per_hr": 0.4})
    monkeypatch.setattr(QP.QB.PgBudgetStore, "units_last_hour", lambda self: {})
    v = QP.evaluate_pace({"quota_band": "RED", "tier": "T2", "family": "PLT", "card_key": "PLT-754"},
                         consume=True, store=st)
    assert not v["admit"] and v["reason"].startswith("pace_concurrency:")
    assert any("INSERT INTO agent_economics_ttest.quota_pace_events" in sql for sql in st.inner.sql)
    assert not any("WITH debit" in sql for sql in st.inner.sql)


def test_normal_fairness_returns_when_no_priority_waits(monkeypatch):
    st = make_store(monkeypatch, tokens=0.01, priority=False)
    v = admit(st)
    assert not v["admit"] and v["reason"] == "pace_fairness_turn:XBF"


def test_priority_lookup_uses_intake_order_and_ignores_high_tiers(monkeypatch, tmp_path):
    (tmp_path / "00-p0-stalled-02-plt-2.md").write_text(chr(10).join(["Card: PLT-2", "Family: PLT"]))
    (tmp_path / "00-p0-stalled-01-plt-1.md").write_text(chr(10).join(["Card: PLT-1", "Family: PLT"]))
    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(tmp_path))
    orders = REAL_PRIORITY_MAP()
    assert orders == {"PLT-1": "00-p0-stalled-01-plt-1.md", "PLT-2": "00-p0-stalled-02-plt-2.md"}
    rows = [
        {"family": "PLT", "card_key": "PLT-2", "tier": "T2"},
        {"family": "PLT", "card_key": "PLT-1", "tier": "T4"},
    ]
    assert QP.choose_priority_wait(rows, orders)["card_key"] == "PLT-2"
    rows[1]["tier"] = "T1"
    assert QP.choose_priority_wait(rows, orders)["card_key"] == "PLT-1"


def test_priority_lookup_failure_preserves_existing_fairness(monkeypatch):
    st = make_store(monkeypatch)
    def fail(*a, **kw):
        raise RuntimeError("unavailable")
    monkeypatch.setattr(QP, "_priority_order_map", fail)
    assert st.priority_wait() is None
    assert not admit(st)["admit"]


def _feed_setup(tmp_path, monkeypatch, approved=True):
    orders = tmp_path / "orders"
    orders.mkdir()
    approvals = {}
    files = {
        "00-ordinary.md": ["Card: PLT-10", "Family: PLT"],
        "00-p0-stalled-17-plt-754.md": ["Card: PLT-754", "Family: PLT", "Band: S2"],
    }
    for name, lines in files.items():
        data = chr(10).join(["ORDERS v2", *lines]).encode()
        (orders / name).write_bytes(data)
        if approved or not name.startswith("00-p0-stalled-"):
            approvals[name] = {"order_sha256": hashlib.sha256(data).hexdigest()}
    ap = tmp_path / "approvals.json"
    ap.write_text(json.dumps(approvals))
    return dict(orders_dir=orders, approvals_path=ap, order_hold_prefixes=("Do not start until",),
                approval_hold_phrases=("held",), held_cards=(), released_cards=())


def test_feed_selects_approved_stalled_order_first_and_respects_holds(tmp_path, monkeypatch):
    args = _feed_setup(tmp_path, monkeypatch)
    find = CF.find_next_approved_order_for_family
    assert find("PLT", **args)["card_key"] == "PLT-754"
    assert find("PLT", **{**args, "held_cards": ("PLT-754",)})["card_key"] == "PLT-10"
    assert find("PLT", **args, seen_card_keys={"PLT-754"})["card_key"] == "PLT-10"


def test_feed_does_not_select_unapproved_stalled_order(tmp_path, monkeypatch):
    args = _feed_setup(tmp_path, monkeypatch, approved=False)
    assert CF.find_next_approved_order_for_family("PLT", **args)["card_key"] == "PLT-10"


@pytest.mark.parametrize("tier,path,debt", [
    ("T4", "00-p0-stalled-17-plt-754.md", []),
    ("T2", "ordinary.md", []),
    ("T2", "00-p0-stalled-17-plt-754.md", ["DEBT-1"]),
])
def test_floored_and_ordinary_quota_waits_keep_release_behavior(monkeypatch, tier, path, debt):
    async def fake_act(fn, *args, **kw):
        return {"status": "quota_wait", "reason": "pace_bucket:-0.1<0.1", "tier": tier}

    async def fail_sleep(duration):
        raise AssertionError("this card must be released")

    monkeypatch.setattr(W, "act", fake_act)
    monkeypatch.setattr(W.workflow, "in_workflow", lambda: True)
    monkeypatch.setattr(W.workflow, "patched", lambda p: not p.startswith("chief-dispatch-routing-ledger"))
    monkeypatch.setattr(W.workflow, "sleep", fail_sleep)
    wf = W.ChiefWorkflow()
    wf._vm_cfg = {"vm_dispatch": {"enabled": True}}
    wf.running = 1
    card = {"card_key": "PLT-754", "order_path": path, "attempt_key": "PLT-754:1", "debt_ids": debt}
    asyncio.run(wf._run_card(card, "PLT"))
    assert wf.queue == []
    assert wf.board()["running"] == 0


@pytest.mark.parametrize("legacy_patches_disabled", [False, True])
def test_temporal_keeps_priority_card_first_and_retries_through_dispatch(monkeypatch, legacy_patches_disabled):
    monkeypatch.setattr(W.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    if legacy_patches_disabled:
        # A restarted long-lived chief memoizes the original patch ids as false.
        real_patched = W.workflow.patched

        def patched(patch_id, **kw):
            if patch_id in ("chief-stalled-priority-queue-v1", "chief-stalled-priority-retain-v1-stable"):
                return False
            return real_patched(patch_id, **kw)

        monkeypatch.setattr(W.workflow, "patched", patched)
    calls = []
    routed = []

    @activity.defn(name="routing_record_dispatch")
    async def route(payload: dict) -> dict:
        routed.append(dict(payload))
        decision = {'Q': 0.775, 'band': 'S2', 'capped_tier': 'T2', 'card_key': 'PLT-754', 'concrete_model': 'gemini-4-neon-medium', 'context_window': 128000, 'debt_escalation': False, 'debt_ids': [], 'effort': 'medium', 'escalated': False, 'estimated_cost_per_step': 0.008, 'family': 'PLT', 'flags': [], 'floor': 0.76, 'latency_ms': 900, 'max_output_tokens': 2048, 'model': 'role-tier-2-balanced', 'original_tier': 'T2', 'prompt_sha256': 'a98c9a07e371458cf367d27d1ea03d7cf99cd5c4774f3de868338e73235f45e2', 'provider': 'provider-a', 'provider_available': True, 'quota_band': 'RED', 'quota_capped': False, 'rate_limit_remaining': 300, 'rationale': 'band=S2 role=implementer floor=0.76 Q=0.775 tier=T2 escalate=False quota_band=RED orig_tier=T2 capped_tier=T2 cap_reason=red_t2_score_needs_t2', 'rework_round': 0, 'role': 'implementer', 'status': 'running', 'temperature': 0.2, 'thinking_budget': 2048, 'thinking_mode': 'on', 'tier': 'T2', 'tier_uplift': 0, 'tool_use': True}
        decision["card_key"] = payload["card_key"]
        return {"ok": True, "decision": decision}

    @activity.defn(name="dispatch_vm_chief_order")
    async def dispatch(cfg: dict, family: str, order: str, card_key: str = "", attempt_key: str = "",
                       conversation_id: str | None = None, task_id: str = "", capability_tier: str = "") -> dict:
        calls.append(card_key)
        n = calls.count(card_key)
        if card_key == "PLT-754" and n > 1:
            return {"card_key": card_key, "status": "ok", "tier": "T2"}
        return {"card_key": card_key, "status": "quota_wait", "tier": "T2", "reason": "pace_bucket:-0.2<0.05"}

    def card(key, path):
        return {"card_key": key, "order_path": path, "attempt_key": key + ":1", "capability_tier": "medium"}

    async def run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            with concurrent.futures.ThreadPoolExecutor(max_workers=2):
                async with Worker(
                    env.client, task_queue="priority-test", workflows=[W.ChiefWorkflow],
                    activities=[route, dispatch], workflow_runner=UnsandboxedWorkflowRunner(),
                ):
                    priority = card("PLT-754", "00-p0-stalled-17-plt-754.md")
                    initial = [
                        card("ORCH-36", "ordinary-orch.md"),
                        priority,
                        card("SMD-24", "ordinary-smd.md"),
                    ]
                    h = await env.client.start_workflow(
                        W.ChiefWorkflow.run,
                        {"chief": "PLT", "wip": 1, "queue": initial,
                         "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}},
                        id="priority-test", task_queue="priority-test",
                    )
                    for _ in range(100):
                        b = await h.query("board")
                        if len(calls) >= 3 and b.get("priority_waiting"):
                            break
                        await asyncio.sleep(0.05)
                    b = await h.query("board")
                    assert calls == ["PLT-754", "ORCH-36", "SMD-24"]
                    assert b["queued"][0] == "PLT-754"
                    assert b["priority_waiting"] == {"card_key": "PLT-754", "tier": "T2"}
                    assert b["running"] == 0

                    await h.signal(W.ChiefWorkflow.enqueue, priority)
                    await env.sleep(timedelta(minutes=6))
                    for _ in range(100):
                        b = await h.query("board")
                        if b["vm_dispatches"]:
                            break
                        await asyncio.sleep(0.05)
                    assert calls.count("PLT-754") == 2
                    assert b["vm_dispatches"][0]["card_key"] == "PLT-754"
                    assert b["vm_dispatches"][0]["status"] == "ok"
                    assert b["queued"] == []
                    retry = [p for p in routed if p["card_key"] == "PLT-754"][-1]
                    assert retry["capability_tier"] == "medium"
                    assert retry["routing_decision"] is None
                    from temporalio.worker import Replayer
                    await Replayer(workflows=[W.ChiefWorkflow], workflow_runner=UnsandboxedWorkflowRunner()).replay_workflow(
                        await h.fetch_history()
                    )
                    await h.terminate()

    asyncio.run(run())
