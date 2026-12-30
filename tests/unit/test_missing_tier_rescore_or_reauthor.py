"""Cards refused at routing for a missing capability tier are re-scored or sent for order re-authoring, never looped."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]

LEGACY_NO_BAND = "ORDERS v2\nCard: PLT-165\nFamily: PLT\nRepository: COPUR/chief-orchestrator\nPriority: high\n\nRework same branch.\n"
LEGACY_WITH_TIER = (
    "ORDERS v2\nCard: PLT-276\nFamily: PLT\nRepository: COPUR/chief-orchestrator\n"
    "Band: S3\nCapabilityTier: high\nEffort: high\n\nScope: rebase rework.\n"
)


def _order(tmp_path: pathlib.Path, name: str, text: str) -> str:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


def test_rescore_reads_scored_band_from_legacy_order_text(tmp_path):
    from orchestrator import missing_tier_recovery as MTR

    card = {
        "card_key": "PLT-276",
        "order_path": _order(tmp_path, "plt-276.md", LEGACY_WITH_TIER),
        "attempt_key": "PLT-276:a",
        "capability_tier": "xhigh",
    }
    out = MTR.rescore_unrouted_card({"family": "PLT", "card": card, "reauthor_dir": str(tmp_path / ".reauthor")})
    assert out["action"] == "scored"
    rd = out["routing_decision"]
    assert rd["band"] == "S3"
    assert rd["effort"] and rd["model"] and rd["concrete_model"].startswith(("gemini-4-carbon-", "gemini-4-neon-"))
    assert out["band_source"] in ("order_band", "order_capability_tier")


def test_rescore_uses_card_band_and_maps_effort_label_xhigh_without_default(tmp_path):
    from orchestrator import missing_tier_recovery as MTR

    base = {"card_key": "PLT-900", "order_path": _order(tmp_path, "x.md", LEGACY_NO_BAND), "attempt_key": "PLT-900:1"}
    a = MTR.rescore_unrouted_card({"family": "PLT", "card": {**base, "band": "S2"}, "reauthor_dir": str(tmp_path / ".reauthor")})
    assert a["action"] == "scored" and a["routing_decision"]["band"] == "S2" and a["band_source"] == "card_band"
    b = MTR.rescore_unrouted_card(
        {"family": "PLT", "card": {**base, "capability_tier": "xhigh"}, "reauthor_dir": str(tmp_path / ".reauthor")}
    )
    assert b["action"] == "scored" and b["routing_decision"]["band"] == "S4"


def test_unscorable_legacy_card_is_sent_for_reauthoring_once_and_never_defaults(tmp_path):
    from orchestrator import missing_tier_recovery as MTR

    rdir = tmp_path / ".reauthor"
    card = {"card_key": "PLT-165", "order_path": _order(tmp_path, "plt-165.md", LEGACY_NO_BAND), "attempt_key": "PLT-165:e"}
    out = MTR.rescore_unrouted_card({"family": "PLT", "card": card, "reauthor_dir": str(rdir)})
    assert out["action"] == "reauthor"
    assert "routing_decision" not in out or out["routing_decision"] is None
    req = pathlib.Path(out["reauthor_request_path"])
    assert req.is_file() and req.parent == rdir
    body = req.read_text(encoding="utf-8")
    assert "PLT-165" in body and "Band:" in body and "re-author" in body.lower()
    again = MTR.rescore_unrouted_card({"family": "PLT", "card": card, "reauthor_dir": str(rdir)})
    assert again["action"] == "reauthor" and again.get("already_requested") is True
    assert len(list(rdir.glob("*.md"))) == 1


def test_priority_high_is_not_treated_as_a_scored_band(tmp_path):
    from orchestrator import missing_tier_recovery as MTR

    card = {"card_key": "PLT-182", "order_path": _order(tmp_path, "plt-182.md", LEGACY_NO_BAND.replace("PLT-165", "PLT-182"))}
    out = MTR.rescore_unrouted_card({"family": "PLT", "card": card, "reauthor_dir": str(tmp_path / ".reauthor")})
    assert out["action"] == "reauthor"


def test_needs_routing_detects_missing_or_unknown_tier_only():
    from orchestrator import missing_tier_recovery as MTR

    tmap = {"low": "low", "medium": "medium", "high": "high", "max": "xhigh"}
    assert MTR.card_needs_routing({"card_key": "A"}, tmap) is True
    assert MTR.card_needs_routing({"card_key": "A", "capability_tier": "xhigh"}, tmap) is True
    assert MTR.card_needs_routing({"card_key": "A", "capability_tier": "high"}, tmap) is False
    assert MTR.card_needs_routing({"card_key": "A", "routing_decision": {"band": "S3"}}, tmap) is False
    assert MTR.card_needs_routing({"card_key": "A", "band": "S1"}, tmap) is True


def _run_chief(cards, dispatch, extra_acts, wfs_extra=()):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import debt_escalation as DE
    from orchestrator import workflows as WF

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
            async with Worker(
                env.client,
                task_queue="el193-missing-tier",
                workflows=[WF.ChiefWorkflow, DE.FailureRecoveryWorkflow, DE.DebtEscalationChildWorkflow, *wfs_extra],
                activities=[dispatch, DE.escalate_tier_activity, DE.redraft_bad_input_activity, *extra_acts],
                activity_executor=ex,
            ):
                handle = await env.client.start_workflow(
                    WF.ChiefWorkflow.run,
                    {"chief": "PLT", "wip": 1, "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}},
                    id="chief-PLT-el193",
                    task_queue="el193-missing-tier",
                )
                for c in cards:
                    await handle.signal(WF.ChiefWorkflow.enqueue, c)
                board: dict = {}
                for _ in range(200):
                    board = await handle.query(WF.ChiefWorkflow.board)
                    if board.get("running", 0) == 0 and not board.get("queued") and (board.get("done", 0) + len(board.get("vm_dispatches") or [])) >= 1:
                        await asyncio.sleep(0.2)
                        board = await handle.query(WF.ChiefWorkflow.board)
                        break
                    await asyncio.sleep(0.05)
                await handle.cancel()
                return board

    return asyncio.run(_run())


def test_chief_scores_card_without_tier_before_dispatch_and_dispatches_with_decision(tmp_path, monkeypatch):
    from temporalio import activity as _act
    from orchestrator import missing_tier_recovery as MTR
    from orchestrator import workflows as WF

    monkeypatch.setattr(WF.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    order = _order(tmp_path, "plt-276.md", LEGACY_WITH_TIER)
    calls: list[dict] = []

    @_act.defn(name="dispatch_vm_chief_order")
    def _dispatch(cfg, family, order_path, card_key="", attempt_key="", conversation_id=None, task_id="", capability_tier="") -> dict:
        routed = ((cfg or {}).get("vm_dispatch") or {}).get("routing_decision")
        calls.append({"card_key": card_key, "routing_decision": routed, "capability_tier": capability_tier})
        if routed is None:
            raise RuntimeError("MissingCapabilityTierError: missing or unknown routed capability_tier")
        return {"status": "ok", "card_key": card_key}

    @_act.defn(name="rescore_unrouted_card")
    def _rescore(payload: dict) -> dict:
        return MTR.rescore_unrouted_card({**payload, "reauthor_dir": str(tmp_path / ".reauthor")})

    board = _run_chief(
        [{"card_key": "PLT-276", "order_path": order, "attempt_key": "PLT-276:x", "capability_tier": "xhigh", "band": "S3"}],
        _dispatch,
        [_rescore],
    )
    assert len(calls) == 2, calls
    assert calls[0]["routing_decision"] is None
    assert calls[1]["routing_decision"] is not None and calls[1]["routing_decision"]["band"] == "S3"
    assert any(r.get("action") == "rescored_missing_tier" for r in board.get("recoveries") or []), board
    assert board["done"] == 1


def test_chief_sends_unscorable_card_for_reauthoring_without_dispatching(tmp_path, monkeypatch):
    from temporalio import activity as _act
    from orchestrator import missing_tier_recovery as MTR
    from orchestrator import workflows as WF

    monkeypatch.setattr(WF.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    order = _order(tmp_path, "plt-165.md", LEGACY_NO_BAND)
    calls: list[str] = []

    @_act.defn(name="dispatch_vm_chief_order")
    def _dispatch(cfg, family, order_path, card_key="", attempt_key="", conversation_id=None, task_id="", capability_tier="") -> dict:
        calls.append(card_key)
        raise RuntimeError("MissingCapabilityTierError: missing or unknown routed capability_tier ''")

    @_act.defn(name="rescore_unrouted_card")
    def _rescore(payload: dict) -> dict:
        return MTR.rescore_unrouted_card({**payload, "reauthor_dir": str(tmp_path / ".reauthor")})

    board = _run_chief(
        [{"card_key": "PLT-165", "order_path": order, "attempt_key": "PLT-165:e"}],
        _dispatch,
        [_rescore],
    )
    assert calls == ["PLT-165"], "the same refusal must not be retried"
    statuses = [d.get("status") for d in board.get("vm_dispatches") or []]
    assert "sent_for_reauthoring" in statuses, board
    assert len(list((tmp_path / ".reauthor").glob("*.md"))) == 1


def test_reconcile_history_routes_past_refusals_once(tmp_path):
    from orchestrator import missing_tier_recovery as MTR

    o276 = _order(tmp_path, "plt-276.md", LEGACY_WITH_TIER)
    o165 = _order(tmp_path, "plt-165.md", LEGACY_NO_BAND)
    refusals = [
        {"card_key": "PLT-276", "attempt_key": "PLT-276:1", "order_path": o276, "capability_tier": "xhigh", "family": "PLT"},
        {"card_key": "PLT-165", "attempt_key": "PLT-165:1", "order_path": o165, "capability_tier": "", "family": "PLT"},
    ]
    state = tmp_path / "reconcile.json"
    rdir = tmp_path / ".reauthor"
    first = MTR.reconcile_refused_cards(refusals, state_path=state, reauthor_dir=rdir)
    by = {r["card_key"]: r for r in first["results"]}
    assert by["PLT-276"]["action"] == "scored"
    assert by["PLT-165"]["action"] == "reauthor"
    second = MTR.reconcile_refused_cards(refusals, state_path=state, reauthor_dir=rdir)
    assert second["results"] == [] and second["already_reconciled"] == 2
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert set(saved["attempts"]) == {"PLT-276:1", "PLT-165:1"}


def test_history_refusal_extraction_pairs_failed_dispatch_with_its_card():
    from orchestrator import missing_tier_recovery as MTR

    events = [
        {"id": 10, "kind": "scheduled", "activity": "dispatch_vm_chief_order",
         "args": [{}, "PLT", "/o/plt-165.md", "PLT-165", "PLT-165:e", None, ""]},
        {"id": 12, "kind": "failed", "scheduled_id": 10,
         "message": "missing or unknown routed capability_tier '' and no routing_decision for PLT-165; refusing default effort/model/thinking"},
        {"id": 20, "kind": "scheduled", "activity": "dispatch_vm_chief_order",
         "args": [{}, "PLT", "/o/plt-1.md", "PLT-1", "PLT-1:a", None, "", "high"]},
        {"id": 22, "kind": "failed", "scheduled_id": 20, "message": "timeout"},
        {"id": 30, "kind": "scheduled", "activity": "dispatch_vm_chief_order",
         "args": [{}, "PLT", "/o/plt-276.md", "PLT-276", "PLT-276:1", None, "", "xhigh"]},
        {"id": 31, "kind": "completed", "scheduled_id": 30},
    ]
    out = MTR.refusals_from_history_events(events, family="PLT")
    assert [r["card_key"] for r in out] == ["PLT-165"]
    assert out[0]["attempt_key"] == "PLT-165:e" and out[0]["order_path"] == "/o/plt-165.md"
