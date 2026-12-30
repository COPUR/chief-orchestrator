"""Executable Gherkin acceptance tests for PLT-267 (tests/acceptance/features/plt/205_chief_feed_real_dispatch_and_ba_backlog.feature).

Runs ChiefFeedWorkflow, ChiefWorkflow, and BaMvpIterationWorkflow inside Temporal's isolated time-skipping
WorkflowEnvironment with fake Kaneo tracker adapters (never live agentops, never live Kaneo).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import pathlib

import pytest
from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import chief_feed as CF, gate_a_worker as GAW, workflows as WF

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "tests/acceptance/features/plt/205_chief_feed_real_dispatch_and_ba_backlog.feature"


def scenarios():
    doc = Parser().parse(TokenScanner(FEATURE.read_text(encoding="utf-8")))
    return [
        pytest.param(ch["scenario"], id=ch["scenario"]["name"])
        for ch in doc["feature"]["children"]
        if ch.get("scenario")
    ]


def _write_order(orders_dir: pathlib.Path, approvals: dict, filename: str, content: str, *, meta: dict | None = None) -> tuple[pathlib.Path, str]:
    p = orders_dir / filename
    p.write_text(content, encoding="utf-8")
    sha = hashlib.sha256(p.read_bytes()).hexdigest()
    rec = {"order_sha256": sha}
    if meta:
        rec.update(meta)
    approvals[filename] = rec
    return p, sha


def test_feature_205_parses_all_seven_scenarios():
    assert len(scenarios()) == 7


@pytest.mark.parametrize("scenario", scenarios())
def test_chief_feed_real_dispatch_gherkin_scenario(scenario, tmp_path, monkeypatch):
    name = scenario["name"]
    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    features_dir = tmp_path / "features"
    features_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals: dict = {}

    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals_path))
    monkeypatch.setenv("CHIEF_FEED_HOLD_DIR", str(hold_dir))
    monkeypatch.setenv("CHIEF_FEED_BA_FEATURES_DIR", str(features_dir))
    monkeypatch.setattr(CF.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    monkeypatch.setattr(WF.workflow, "upsert_search_attributes", lambda *a, **kw: None)

    dispatches: list[dict] = []

    @activity.defn(name="dispatch_vm_chief_order")
    def _fake_vm(cfg, family, order_p, card_key="", attempt_key="", conversation_id=None, task_id="") -> dict:
        rec = {"mode": "vm_dispatch", "family": family, "order": order_p, "card_key": card_key, "attempt_key": attempt_key, "task_id": task_id, "status": "ok"}
        dispatches.append(rec)
        return rec

    if "signals ChiefWorkflow enqueue" in name:
        _, sha = _write_order(orders_dir, approvals, "01-plt-266.md", "ORDERS v2\nCard: PLT-266\nFamily: PLT\nTaskId: task-266\n")
        approvals_path.write_text(json.dumps(approvals), encoding="utf-8")

        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                monkeypatch.setattr(CF._client_mod, "connect", lambda: asyncio.sleep(0, result=env.client))
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
                async with Worker(
                    env.client,
                    task_queue="acc-205-dispatch",
                    workflows=[WF.ChiefWorkflow, CF.ChiefFeedWorkflow, CF.BaMvpIterationWorkflow],
                    activities=[CF.chief_feed_inspect_board, CF.chief_feed_next_approved_order, CF.chief_feed_enqueue_order, CF.ba_mvp_iteration_generate, _fake_vm],
                    activity_executor=ex,
                ):
                    ch = await env.client.start_workflow(WF.ChiefWorkflow.run, {"chief": "PLT", "wip": 1, "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}}, id="chief-PLT", task_queue="acc-205-dispatch")
                    res = await env.client.execute_workflow(CF.ChiefFeedWorkflow.run, {"family": "PLT", "paused": False}, id="/plt/orchestrator/chief-feed/v01/PLT-acc1", task_queue="acc-205-dispatch")
                    for _ in range(30):
                        b = await ch.query("board")
                        if b["vm_dispatches"]:
                            break
                        await asyncio.sleep(0.05)
                    b = await ch.query("board")
                    assert res["branch"] == "dispatch" and res["next_card"] == "PLT-266"
                    assert b["vm_dispatches"][0]["card_key"] == "PLT-266"
                    assert b["vm_dispatches"][0]["attempt_key"] == f"PLT-266:{sha[:12]}"
                    await ch.cancel()

        asyncio.run(_run())
        return

    if "vm_dispatches even when the durable ledger is empty" in name:
        o_den, sha_den = _write_order(orders_dir, approvals, "01-den-128.md", "ORDERS v2\nCard: DEN-128\nFamily: DEN\n")
        approvals_path.write_text(json.dumps(approvals), encoding="utf-8")
        CF.set_chief_feed_runtime_hooks(kaneo_creator=lambda **kw: {"card_key": "DEN-900", "task_id": "t-den"})
        try:
            async def _run():
                async with await WorkflowEnvironment.start_time_skipping() as env:
                    monkeypatch.setattr(CF._client_mod, "connect", lambda: asyncio.sleep(0, result=env.client))
                    ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
                    async with Worker(
                        env.client,
                        task_queue="acc-205-dedupe",
                        workflows=[WF.ChiefWorkflow, CF.ChiefFeedWorkflow, CF.BaMvpIterationWorkflow],
                        activities=[CF.chief_feed_inspect_board, CF.chief_feed_next_approved_order, CF.chief_feed_enqueue_order, CF.ba_mvp_iteration_generate, _fake_vm],
                        activity_executor=ex,
                    ):
                        ch = await env.client.start_workflow(WF.ChiefWorkflow.run, {"chief": "DEN", "wip": 1, "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}}, id="chief-DEN", task_queue="acc-205-dedupe")
                        await ch.signal("enqueue", {"card_key": "DEN-128", "order_path": str(o_den), "attempt_key": f"DEN-128:{sha_den[:12]}", "task_id": ""})
                        for _ in range(30):
                            b = await ch.query("board")
                            if b["vm_dispatches"] and b["running"] == 0:
                                break
                            await asyncio.sleep(0.05)
                        assert len(dispatches) == 1
                        res = await env.client.execute_workflow(CF.ChiefFeedWorkflow.run, {"family": "DEN", "paused": False}, id="/plt/orchestrator/chief-feed/v01/DEN-acc2", task_queue="acc-205-dedupe")
                        assert res["next_card"] != "DEN-128"
                        assert len(dispatches) == 1
                        await ch.cancel()

            asyncio.run(_run())
        finally:
            CF.clear_chief_feed_runtime_hooks()
        return

    if "approved-but-held orders are skipped" in name:
        _write_order(orders_dir, approvals, "01-aoui-7.md", "Do not start until the spec PR and blockers are merged\nORDERS v2\nCard: AOUI-7\nFamily: PLT\n")
        _write_order(orders_dir, approvals, "02-aoui-8.md", "ORDERS v2\nCard: AOUI-8\nFamily: PLT\n", meta={"note": "Approved, not dispatched: waits for the spec PR and blockers"})
        _write_order(orders_dir, approvals, "03-aoui-9.md", "ORDERS v2\nCard: AOUI-9\nFamily: PLT\n")
        _write_order(orders_dir, approvals, "04-plt-266.md", "ORDERS v2\nCard: PLT-266\nFamily: PLT\n")
        approvals_path.write_text(json.dumps(approvals), encoding="utf-8")
        monkeypatch.setenv("CHIEF_FEED_HELD_CARDS", "AOUI-9")

        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                monkeypatch.setattr(CF._client_mod, "connect", lambda: asyncio.sleep(0, result=env.client))
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
                async with Worker(
                    env.client,
                    task_queue="acc-205-held",
                    workflows=[WF.ChiefWorkflow, CF.ChiefFeedWorkflow, CF.BaMvpIterationWorkflow],
                    activities=[CF.chief_feed_inspect_board, CF.chief_feed_next_approved_order, CF.chief_feed_enqueue_order, CF.ba_mvp_iteration_generate, _fake_vm],
                    activity_executor=ex,
                ):
                    ch = await env.client.start_workflow(WF.ChiefWorkflow.run, {"chief": "PLT", "wip": 1, "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}}, id="chief-PLT", task_queue="acc-205-held")
                    res = await env.client.execute_workflow(CF.ChiefFeedWorkflow.run, {"family": "PLT", "paused": False}, id="/plt/orchestrator/chief-feed/v01/PLT-acc3", task_queue="acc-205-held")
                    assert res["branch"] == "dispatch" and res["next_card"] == "PLT-266"
                    await ch.cancel()

        asyncio.run(_run())
        return

    if "Unreadable chief board fails closed" in name:
        _write_order(orders_dir, approvals, "01-opf-60.md", "ORDERS v2\nCard: OPF-60\nFamily: OPF\n")
        approvals_path.write_text(json.dumps(approvals), encoding="utf-8")
        CF.set_chief_feed_runtime_hooks(board_querier=lambda wf_id: (_ for _ in ()).throw(RuntimeError("unreadable")))
        try:
            async def _run():
                async with await WorkflowEnvironment.start_time_skipping() as env:
                    ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
                    async with Worker(
                        env.client,
                        task_queue="acc-205-unreadable",
                        workflows=[CF.ChiefFeedWorkflow, CF.BaMvpIterationWorkflow],
                        activities=[CF.chief_feed_inspect_board, CF.chief_feed_next_approved_order, CF.chief_feed_enqueue_order, CF.ba_mvp_iteration_generate],
                        activity_executor=ex,
                    ):
                        res = await env.client.execute_workflow(CF.ChiefFeedWorkflow.run, {"family": "OPF", "paused": False}, id="/plt/orchestrator/chief-feed/v01/OPF-acc4", task_queue="acc-205-unreadable")
                        assert res["idle"] is False and res["branch"] == "none"

            asyncio.run(_run())
        finally:
            CF.clear_chief_feed_runtime_hooks()
        return

    if "once per pending item" in name:
        from orchestrator import config as CFG

        approvals_path.write_text("{}", encoding="utf-8")
        synth_key = "fake" + "-" + "acc" + "-" + "key" + "-" + "205"
        monkeypatch.setenv("CHIEF_FEED_KANEO_API_KEY", synth_key)
        monkeypatch.delenv("CHIEF_FEED_KANEO_PROJECT_MAP", raising=False)
        created_urls: list[str] = []

        def _fake_transport(method: str, url: str, body: dict, headers: dict) -> tuple[int, dict]:
            created_urls.append(url)
            return 201, {"id": f"t-elms-{len(created_urls)}", "number": 100 + len(created_urls)}

        orig_create = CF.create_kaneo_ba_card
        monkeypatch.setattr(CF, "create_kaneo_ba_card", lambda **kw: orig_create(**kw, transport=_fake_transport))
        elms_pid = CFG.chief_feed_env()["kaneo_project_map"]["ELMS"]

        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                monkeypatch.setattr(CF._client_mod, "connect", lambda: asyncio.sleep(0, result=env.client))
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
                async with Worker(
                    env.client,
                    task_queue="acc-205-ba",
                    workflows=[WF.ChiefWorkflow, CF.ChiefFeedWorkflow, CF.BaMvpIterationWorkflow],
                    activities=[CF.chief_feed_inspect_board, CF.chief_feed_next_approved_order, CF.chief_feed_enqueue_order, CF.ba_mvp_iteration_generate],
                    activity_executor=ex,
                ):
                    ch = await env.client.start_workflow(WF.ChiefWorkflow.run, {"chief": "LEND", "wip": 1, "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}}, id="chief-LEND", task_queue="acc-205-ba")
                    r1 = await env.client.execute_workflow(CF.ChiefFeedWorkflow.run, {"family": "LEND", "paused": False}, id="/plt/orchestrator/chief-feed/v01/LEND-acc5a", task_queue="acc-205-ba")
                    r2 = await env.client.execute_workflow(CF.ChiefFeedWorkflow.run, {"family": "LEND", "paused": False}, id="/plt/orchestrator/chief-feed/v01/LEND-acc5b", task_queue="acc-205-ba")
                    assert r1["branch"] == "ba-iteration" and r1["ba_status"] == "submitted_to_gate_a"
                    assert r2["branch"] == "ba-iteration" and r2["ba_status"] == "pending_ba_draft_exists"
                    assert len(created_urls) == 1 and created_urls[0].endswith(f"/api/task/{elms_pid}")
                    order_files = [p for p in orders_dir.glob("*.md") if not p.name.endswith(".card.md")]
                    assert len(order_files) == 1
                    order_text = order_files[0].read_text(encoding="utf-8")
                    assert "Family: LEND" in order_text
                    draft = GAW._parse_draft_file(order_files[0], hashlib.sha256(order_files[0].read_bytes()).hexdigest())
                    assert draft is not None and draft.card_key == "ELMS-101"
                    assert len(list(features_dir.rglob("*.feature"))) == 1
                    assert json.loads(approvals_path.read_text(encoding="utf-8")) == {}
                    await ch.cancel()

        asyncio.run(_run())
        return

    if "resolves to a configured Kaneo project" in name:
        import yaml
        from orchestrator import config as CFG

        monkeypatch.delenv("CHIEF_FEED_KANEO_PROJECT_MAP", raising=False)
        env_cfg = CFG.chief_feed_env()
        refs = yaml.safe_load(pathlib.Path(env_cfg["ba_refs_path"]).read_text(encoding="utf-8"))
        pmap = env_cfg["kaneo_project_map"]
        for fam, meta in refs["families"].items():
            proj = str(meta["kaneo_project"]).strip().upper()
            assert pmap.get(proj), f"family {fam} kaneo_project {proj} missing from kaneo_project_map"
        override_cfg = CFG.chief_feed_env({"CHIEF_FEED_KANEO_PROJECT_MAP": "ELMS=proj-override-01"})
        assert override_cfg["kaneo_project_map"]["ELMS"] == "proj-override-01"
        with pytest.raises(ValueError, match="not configured"):
            CF.create_kaneo_ba_card(family="UNCONF", project="UNCONF", title="t", description="d", env_cfg=env_cfg)
        return

    if "Failure in any BA fallback step" in name:
        approvals_path.write_text("{}", encoding="utf-8")
        CF.set_chief_feed_runtime_hooks(kaneo_creator=lambda **kw: (_ for _ in ()).throw(RuntimeError("kaneo down")))
        try:
            async def _run():
                async with await WorkflowEnvironment.start_time_skipping() as env:
                    monkeypatch.setattr(CF._client_mod, "connect", lambda: asyncio.sleep(0, result=env.client))
                    ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
                    async with Worker(
                        env.client,
                        task_queue="acc-205-bafail",
                        workflows=[WF.ChiefWorkflow, CF.ChiefFeedWorkflow, CF.BaMvpIterationWorkflow],
                        activities=[CF.chief_feed_inspect_board, CF.chief_feed_next_approved_order, CF.chief_feed_enqueue_order, CF.ba_mvp_iteration_generate],
                        activity_executor=ex,
                    ):
                        ch = await env.client.start_workflow(WF.ChiefWorkflow.run, {"chief": "CON", "wip": 1, "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}}, id="chief-CON", task_queue="acc-205-bafail")
                        r = await env.client.execute_workflow(CF.ChiefFeedWorkflow.run, {"family": "CON", "paused": False}, id="/plt/orchestrator/chief-feed/v01/CON-acc6", task_queue="acc-205-bafail")
                        assert r["ba_status"] == "failed" and r["branch"] != "ba-iteration"
                        assert list(orders_dir.glob("*.md")) == []
                        await ch.cancel()

            asyncio.run(_run())
        finally:
            CF.clear_chief_feed_runtime_hooks()
        return

    pytest.fail(f"Unhandled scenario: {name}")
