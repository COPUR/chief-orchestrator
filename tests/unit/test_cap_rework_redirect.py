"""Cap-reached families redirect the feed to rework their oldest open PR."""

from __future__ import annotations

import concurrent.futures
import json
from pathlib import Path

import pytest
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import chief_feed as CF


def _prs():
    return [
        {"number": 12, "title": "newer", "headRefName": "feat/b", "headRefOid": "bbb", "createdAt": "2026-12-20T00:00:00Z"},
        {"number": 7, "title": "oldest", "headRefName": "feat/a", "headRefOid": "aaa", "createdAt": "2026-12-01T00:00:00Z"},
        {"number": 9, "title": "middle", "headRefName": "feat/c", "headRefOid": "ccc", "createdAt": "2026-12-10T00:00:00Z"},
    ]


def _creator(**kwargs):
    n = _creator.n = getattr(_creator, "n", 200) + 1
    return {"card_key": f"DEN-{n}", "task_id": f"task-{n}"}


def _plan(tmp_path, prs=None, **kw):
    return CF.plan_cap_rework_intake(
        "DEN",
        repo="COPUR/daily-ev-news-agent",
        open_prs=prs if prs is not None else _prs(),
        intake_dir=tmp_path / "intake",
        state_path=tmp_path / "cap-rework-state.json",
        dispatched_cards=kw.pop("dispatched_cards", set()),
        gate_b_reasons=kw.pop("gate_b_reasons", {"7": ["ci_failed", "coverage_below_85", "manifest_broken", "independent_audit_missing"]}),
        family_has_open_debt=kw.pop("family_has_open_debt", True),
        kaneo_creator=kw.pop("kaneo_creator", _creator),
        debt_recorder=kw.pop("debt_recorder", None),
        **kw,
    )


def test_cap_rework_targets_oldest_open_pr_and_scores_debt_escalated_tier(tmp_path):
    res = _plan(tmp_path)
    assert res["status"] == "submitted_to_gate_a"
    assert res["pr_number"] == 7
    order = Path(res["order_path"])
    text = order.read_text()
    assert order.parent == tmp_path / "intake"
    assert "Card: DEN-" in text
    assert "Family: DEN" in text
    assert "#7" in text
    assert "rebase" in text.lower()
    assert "Band: S" in text
    assert "CapabilityTier:" in text
    assert "Effort:" in text
    assert res["tier"] in {"T2", "T3", "T4"}
    assert res["effort"] in {"medium", "high", "xhigh"}
    assert res["model"].startswith("gemini-4-")
    assert "neon" in res["model"] or "carbon" in res["model"]
    # debt escalation raises the tier at least one step above the scored base
    assert res["tier_uplift"] >= 1
    card = order.with_name(order.stem + ".card.md")
    assert card.is_file()
    assert "Feature:" in card.read_text()


def test_pending_rework_order_is_not_duplicated(tmp_path):
    first = _plan(tmp_path)
    second = _plan(tmp_path)
    assert second["status"] == "cap_rework_pending_gate_a"
    assert second["card_key"] == first["card_key"]
    orders = [p for p in (tmp_path / "intake").glob("cap-rework-*.md") if not p.name.endswith(".card.md")]
    assert len(orders) == 1


def test_unchanged_head_after_failed_rework_escalates_one_tier(tmp_path):
    first = _plan(tmp_path, gate_b_reasons={})
    assert first["tier"] != "T4"
    again = _plan(tmp_path, dispatched_cards={first["card_key"]}, gate_b_reasons={})
    assert again["status"] == "submitted_to_gate_a"
    assert again["pr_number"] == 7
    assert again["card_key"] != first["card_key"]
    order = {"T1": 1, "T2": 2, "T3": 3, "T4": 4}
    assert order[again["tier"]] == order[first["tier"]] + 1 or first["tier"] == "T4"


def test_unchanged_head_at_top_tier_records_debt_and_moves_to_next_oldest(tmp_path):
    recorded = []

    def recorder(**kwargs):
        recorded.append(kwargs)
        return {"debt_id": "DEBT-DEN-TEST"}

    state_path = tmp_path / "cap-rework-state.json"
    state_path.write_text(json.dumps({
        "DEN": {
            "prs": {
                "7": {
                    "head_sha": "aaa",
                    "tier": "T4",
                    "card_key": "DEN-150",
                    "status": "dispatched",
                }
            }
        }
    }))
    res = _plan(tmp_path, dispatched_cards={"DEN-150"}, debt_recorder=recorder)
    assert res["status"] == "submitted_to_gate_a"
    assert res["pr_number"] == 9
    assert recorded and recorded[0]["family"] == "DEN"
    assert "7" in recorded[0]["src_ref"]


def test_changed_head_allows_same_pr_without_requiring_escalation(tmp_path):
    state_path = tmp_path / "cap-rework-state.json"
    state_path.write_text(json.dumps({
        "DEN": {
            "prs": {
                "7": {
                    "head_sha": "old",
                    "tier": "T3",
                    "card_key": "DEN-150",
                    "status": "dispatched",
                }
            }
        }
    }))
    res = _plan(tmp_path, dispatched_cards={"DEN-150"})
    assert res["pr_number"] == 7
    assert res["status"] == "submitted_to_gate_a"


def test_temporal_feed_redirects_cap_reached_to_rework_intake(monkeypatch):
    calls = []
    monkeypatch.setattr(CF.workflow, "upsert_search_attributes", lambda attrs: None)

    @activity.defn(name="chief_feed_inspect_board")
    def _inspect(family: str) -> dict:
        return {"family": family, "running": 0, "queued": 0, "held": False, "idle": True}

    @activity.defn(name="chief_feed_next_approved_order")
    def _next(family: str) -> dict | None:
        return None

    @activity.defn(name="chief_feed_enqueue_order")
    def _enqueue(family: str, order: dict) -> dict:
        raise AssertionError("rework must go through intake and Gate A, not direct enqueue")

    @activity.defn(name="ba_mvp_iteration_generate")
    def _ba(payload: dict) -> dict:
        return {"status": "ba_open_pr_cap_reached", "family": payload["family"], "error": "open PR cap reached"}

    @activity.defn(name="chief_feed_cap_rework_intake")
    def _rework(payload: dict) -> dict:
        calls.append(payload)
        return {"status": "submitted_to_gate_a", "card_key": "DEN-201", "pr_number": 7, "family": payload["family"]}

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
            async with Worker(
                env.client,
                task_queue="cap-rework",
                workflows=[CF.ChiefFeedWorkflow, CF.BaMvpIterationWorkflow],
                activities=[_inspect, _next, _enqueue, _ba, _rework],
                activity_executor=ex,
            ):
                return await env.client.execute_workflow(
                    CF.ChiefFeedWorkflow.run,
                    {"family": "DEN"},
                    id="cap-rework-feed",
                    task_queue="cap-rework",
                )

    import asyncio
    state = asyncio.run(_run())
    assert calls and calls[0]["family"] == "DEN"
    assert state["branch"] == "cap-rework"
    assert state["next_card"] == "DEN-201"


def test_lend_rework_uses_configured_kaneo_project(tmp_path):
    seen = {}

    def creator(**kwargs):
        seen.update(kwargs)
        return {"card_key": "ELMS-163", "task_id": "task-lend"}

    res = CF.plan_cap_rework_intake(
        "LEND",
        repo="COPUR/enhanced-loan-management",
        open_prs=[{"number": 26, "title": "oldest", "headRefName": "feat/lend", "headRefOid": "lll", "createdAt": "2026-12-25T16:11:07Z"}],
        intake_dir=tmp_path / "intake",
        state_path=tmp_path / "state.json",
        gate_b_reasons={"26": ["ci_failed", "coverage_below_85", "manifest_broken"]},
        family_has_open_debt=True,
        kaneo_creator=creator,
        kaneo_project="ELMS",
    )
    assert seen["project"] == "ELMS"
    assert res["card_key"] == "ELMS-163"
    assert res["pr_number"] == 26
