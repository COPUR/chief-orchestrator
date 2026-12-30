"""Per-PR rework budget across head changes and reconciliation of stale pending rework."""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import time
from pathlib import Path

import pytest
import yaml
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import chief_feed as CF
from orchestrator import debt_escalation as DE

REPO = "COPUR/EV_PnC_Consent_decision"


class Env:
    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        self.intake = tmp_path / "intake"
        self.intake.mkdir()
        self.hold = tmp_path / "locks"
        self.hold.mkdir()
        self.results = tmp_path / "results"
        self.results.mkdir()
        self.dispatch = tmp_path / "dispatch.json"
        self.dispatch.write_text("{}")
        self.ledger = self.hold / "chief-feed-ledger.json"
        self.state = self.hold / "cap-rework-state.json"
        refs = tmp_path / "refs.yaml"
        refs.write_text(yaml.safe_dump({"families": {"CON": {
            "repo": REPO, "kaneo_project": "CON", "feature_dir": "features",
            "increments": [
                {"slug": "consent_audit", "title": "Consent audit", "use_case_id": "UC-EV-01",
                 "feature_set_id": "CON-FS-01", "feature_id": "CON-F01", "story_points": 3, "band": "S2"},
                {"slug": "consent_revoke", "title": "Consent revoke", "use_case_id": "UC-EV-02",
                 "feature_set_id": "CON-FS-02", "feature_id": "CON-F02", "story_points": 3, "band": "S2"},
            ],
        }}}))
        self.env = dict(CF._cfg_mod.chief_feed_env({}))
        self.env.update({
            "ba_refs_path": str(refs), "orders_dir": str(self.intake), "hold_dir": str(self.hold),
            "ledger_path": str(self.ledger), "approvals_path": str(tmp_path / "approvals.json"),
            "family_repo_roots": {}, "explicit_family_repo_roots": {},
            "ba_features_dir_overridden": True, "ba_features_dir": str(tmp_path / "features"),
            "cap_rework_pending_timeout_s": 7200,
        })
        self.vm = {"enabled": True, "state_file": str(self.dispatch), "result_dir": str(self.results), "timeout_s": 2790}
        self.prs = [
            {"number": 14, "title": "oldest", "headRefName": "feat/a", "headRefOid": "a1", "createdAt": "2026-12-01"},
            {"number": 24, "title": "next", "headRefName": "feat/b", "headRefOid": "b1", "createdAt": "2026-12-02"},
            {"number": 25, "title": "last", "headRefName": "feat/c", "headRefOid": "c1", "createdAt": "2026-12-03"},
        ]
        self.debt = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
        self.board = {"queued": [], "running": 0, "done": 0, "vm_dispatches": [], "recoveries": []}
        self.n = 76
        monkeypatch.setattr(CF, "_RUNTIME_HOOKS", {"open_prs_fetcher": lambda repo: [dict(p) for p in self.prs]})
        monkeypatch.setattr(CF._cfg_mod, "chief_feed_env", lambda *a, **k: dict(self.env))
        real_cfg = CF._cfg_mod.cfg()
        monkeypatch.setattr(CF._cfg_mod, "cfg", lambda *a, **k: {**real_cfg, "vm_dispatch": self.vm})
        monkeypatch.setattr(DE, "open_debt_store", lambda *a, **k: self.debt)
        monkeypatch.setattr(CF, "_fetch_open_prs_with_heads", lambda repo: [dict(p) for p in self.prs])
        monkeypatch.setattr(CF, "_fetch_open_prs_for_repo", lambda repo: [dict(p) for p in self.prs])
        monkeypatch.setattr(CF, "_latest_gate_b_reasons", lambda *a, **k: [])
        monkeypatch.setattr(CF, "create_kaneo_ba_card", self.create)
        monkeypatch.setattr(CF, "_default_board_querier", lambda wf: self.board)

    def create(self, **kw):
        self.n += 1
        return {"card_key": f"CON-{self.n}", "task_id": f"task-{self.n}"}

    def plan(self):
        return CF.chief_feed_cap_rework_intake({"family": "CON"})

    def finish(self, order, status="ok", *, source="dispatch"):
        card = order["card_key"]
        out = {
            "family": "CON", "card_key": card, "attempt_key": card + ":abc",
            "order": order["order_path"], "status": status, "exit_code": 0 if status == "ok" else 3,
            "result": {"structured_output": {"status": "blocked" if status != "ok" else "done"}},
        }
        if source == "dispatch":
            data = json.loads(self.dispatch.read_text())
            data[out["attempt_key"]] = out
            self.dispatch.write_text(json.dumps(data))
        elif source == "file":
            rec = dict(out)
            rec.pop("card_key")
            (self.results / f"CON-{card}.json").write_text(json.dumps(rec))
        elif source == "temporal":
            self.board["vm_dispatches"].append(out)
        return out


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def test_budget_survives_head_changes_and_exhaustion_records_debt(env, monkeypatch):
    first = env.plan()
    assert (first["pr_number"], first["tier"]) == (14, "T3")
    env.finish(first)
    env.prs[0]["headRefOid"] = "a2"
    second = env.plan()
    assert (second["pr_number"], second["tier"]) == (14, "T4")
    env.finish(second, "failed")
    env.prs[0]["headRefOid"] = "a3"
    monkeypatch.setattr(CF, "_latest_gate_b_reasons", lambda repo, num, *a: ["ci_failed", "coverage_below_85"] if num == 14 else [])
    third = env.plan()
    assert third["pr_number"] == 24
    debts = env.debt.open_debt_for(family="CON", repo=REPO)
    assert len(debts) == 1
    assert debts[0]["gate"] == "gate_b" and debts[0]["src_ref"] == REPO + "#14"
    assert "ci_failed" in debts[0]["finding"] and "coverage_below_85" in debts[0]["finding"]
    ledger = json.loads(env.ledger.read_text())
    budget = ledger["cap_rework_budget"][f"CON|{REPO}|14"]
    assert budget["status"] == "exhausted"
    assert [a["tier"] for a in budget["attempts"]] == ["T3", "T4"]

    # Losing the compatibility state must not reset the durable budget.
    env.finish(third)
    saved = json.loads(env.ledger.read_text())
    env.state.unlink()
    fourth = env.plan()
    assert fourth["pr_number"] == 24 and fourth["tier"] == "T4"
    assert len(env.debt.open_debt_for(family="CON", repo=REPO)) == 1
    assert saved["cap_rework_budget"][f"CON|{REPO}|14"]["status"] == "exhausted"


def test_legacy_state_and_historical_orders_are_migrated(env):
    for card, tier, head in [("CON-60", "T3", "old1"), ("CON-61", "T4", "old2")]:
        (env.intake / f"cap-rework-con-pr14-{card.lower()}.md").write_text(
            f"ORDERS v2\nCard: {card}\nFamily: CON\nRepository: {REPO}\nRoutingTier: {tier}\n"
            f"ReworkPr: 14\nReworkHead: {head}\n")
    env.state.write_text(json.dumps({"CON": {"prs": {
        "14": {"card_key": "CON-61", "tier": "T4", "head_sha": "old2", "status": "dispatched"},
        "24": {"card_key": "CON-62", "tier": "T3", "head_sha": "older", "status": "dispatched"},
    }}}))
    res = env.plan()
    assert (res["pr_number"], res["tier"]) == (24, "T4")
    assert env.debt.open_debt_for(family="CON", repo=REPO)[0]["src_ref"] == REPO + "#14"


def test_budget_is_separate_per_repository(env):
    env.ledger.write_text(json.dumps({"attempt_keys": [], "card_keys": [], "cap_rework_budget": {
        "CON|COPUR/another-repo|14": {"family": "CON", "repo": "COPUR/another-repo", "pr_number": 14,
                                      "attempts": [{"card_key": "CON-1", "tier": "T4"}], "status": "exhausted"}
    }}))
    first = env.plan()
    assert first["pr_number"] == 14 and first["tier"] == "T3"
    # Later ledger writes preserve the budget.
    CF.DurableFeedLedger(env.ledger).record(card_key="CON-99", attempt_key="CON-99:x")
    data = json.loads(env.ledger.read_text())
    assert f"CON|{REPO}|14" in data["cap_rework_budget"]
    assert "CON|COPUR/another-repo|14" in data["cap_rework_budget"]


@pytest.mark.parametrize("source", ["dispatch", "file", "temporal"])
def test_completed_session_missing_from_feed_ledger_clears_pending(env, source):
    first = env.plan()
    # Model the live CON-76 case: the T4 session completed but the feed ledger never recorded the card.
    st = json.loads(env.state.read_text())
    assert st["CON"]["pending"]["card_key"] == first["card_key"]
    env.finish(first, source=source)
    nxt = env.plan()
    assert nxt["status"] == "submitted_to_gate_a"
    assert nxt["card_key"] != first["card_key"]
    assert (nxt["pr_number"], nxt["tier"]) == (14, "T4")
    assert CF.DurableFeedLedger(env.ledger).is_seen(card_key=first["card_key"])


def test_pending_without_result_waits_until_timeout_then_is_retired(env):
    first = env.plan()
    assert env.plan()["status"] == "cap_rework_pending_gate_a"
    old = time.time() - 7300
    os.utime(first["order_path"], (old, old))
    st = json.loads(env.state.read_text())
    if "created_at" in st["CON"]["pending"]:
        st["CON"]["pending"]["created_at"] = old
        env.state.write_text(json.dumps(st))
    nxt = env.plan()
    assert nxt["status"] == "submitted_to_gate_a"
    assert nxt["card_key"] != first["card_key"]
    assert (nxt["pr_number"], nxt["tier"]) == (14, "T4")
    # The timed-out order must never be dispatched later.
    assert CF.DurableFeedLedger(env.ledger).is_seen(card_key=first["card_key"])


def test_pending_card_still_active_in_temporal_is_not_cleared(env):
    first = env.plan()
    env.board["queued"] = [first["card_key"]]
    old = time.time() - 7300
    os.utime(first["order_path"], (old, old))
    res = env.plan()
    assert res["status"] == "cap_rework_pending_gate_a"
    assert res["card_key"] == first["card_key"]


def _exhaust_all(env):
    for _ in range(12):
        res = env.plan()
        if res["status"] == "cap_rework_no_eligible_pr":
            return res
        env.finish(res)
        for pr in env.prs:
            if pr["number"] == res["pr_number"]:
                pr["headRefOid"] += "x"
    raise AssertionError("rework budget did not terminate")


def test_ba_generation_bypasses_cap_only_after_all_open_prs_are_exhausted(env):
    payload = {"family": "CON", "ba_refs_path": env.env["ba_refs_path"]}
    assert CF.ba_mvp_iteration_generate(payload)["status"] == "ba_open_pr_cap_reached"
    # A caller cannot bypass the cap while rework remains eligible.
    assert CF.ba_mvp_iteration_generate({**payload, "exhausted_rework_fallback": True})["status"] == "ba_open_pr_cap_reached"
    _exhaust_all(env)
    assert len(env.debt.open_debt_for(family="CON", repo=REPO)) == 3
    assert CF.ba_mvp_iteration_generate(payload)["status"] == "ba_open_pr_cap_reached"
    fallback = CF.ba_mvp_iteration_generate({**payload, "exhausted_rework_fallback": True})
    assert fallback["status"] == "submitted_to_gate_a", fallback

    # A newly opened PR restores normal cap behaviour and is reworked first.
    Path(fallback["order_path"]).unlink()
    env.prs.append({"number": 30, "title": "new", "headRefName": "feat/new", "headRefOid": "n1", "createdAt": "2026-12-20"})
    assert CF.ba_mvp_iteration_generate({**payload, "exhausted_rework_fallback": True})["status"] == "ba_open_pr_cap_reached"
    assert env.plan()["pr_number"] == 30


def test_exhausted_fallback_generates_new_work_when_configured_increments_are_used(env):
    _exhaust_all(env)
    env.prs[0].update(title="Consent audit", headRefName="feature/consent_audit")
    env.prs[1].update(title="Consent revoke", headRefName="feature/consent_revoke")
    payload = {"family": "CON", "ba_refs_path": env.env["ba_refs_path"], "exhausted_rework_fallback": True}
    res = CF.ba_mvp_iteration_generate(payload)
    assert res["status"] == "submitted_to_gate_a", res
    text = Path(res["order_path"]).read_text()
    assert "CapabilityTier:" in text and "Effort:" in text
    assert "ReworkPr:" not in text


@pytest.mark.parametrize("rework_status,expect", [
    ("cap_rework_no_eligible_pr", "ba-iteration"),
    ("cap_rework_failed", "none"),
])
def test_temporal_feed_falls_back_to_ba_only_when_all_rework_is_exhausted(monkeypatch, rework_status, expect):
    monkeypatch.setattr(CF.workflow, "upsert_search_attributes", lambda attrs: None)
    ba_calls = []

    @activity.defn(name="chief_feed_inspect_board")
    def _inspect(family: str) -> dict:
        return {"family": family, "running": 0, "queued": 0, "held": False, "idle": True}

    @activity.defn(name="chief_feed_next_approved_order")
    def _next(family: str) -> dict | None:
        return None

    @activity.defn(name="ba_mvp_iteration_generate")
    def _ba(payload: dict) -> dict:
        ba_calls.append(payload)
        if payload.get("exhausted_rework_fallback"):
            return {"status": "submitted_to_gate_a", "card_key": "CON-90", "family": "CON"}
        return {"status": "ba_open_pr_cap_reached", "family": "CON", "error": "cap"}

    @activity.defn(name="chief_feed_cap_rework_intake")
    def _rework(payload: dict) -> dict:
        return {"status": rework_status, "family": "CON"}

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
            async with Worker(env.client, task_queue="cap-budget",
                              workflows=[CF.ChiefFeedWorkflow, CF.BaMvpIterationWorkflow],
                              activities=[_inspect, _next, _ba, _rework], activity_executor=ex):
                return await env.client.execute_workflow(
                    CF.ChiefFeedWorkflow.run, {"family": "CON"}, id="cap-budget-feed", task_queue="cap-budget")

    state = asyncio.run(_run())
    assert state["branch"] == expect, (state, ba_calls)
    assert len(ba_calls) == (2 if expect == "ba-iteration" else 1)

