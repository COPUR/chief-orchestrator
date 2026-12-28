"""TDD unit & Temporal tests for PLT-267: real ChiefWorkflow dispatch, board query, durable dedupe, and BA backlog."""

from __future__ import annotations

import hashlib
import json
import pathlib

import pytest

from orchestrator import chief_feed as CF


def test_real_enqueue_signals_chief_workflow_and_fails_on_error(tmp_path):
    signalled: list[tuple[str, str, dict]] = []

    def _ok_signaller(wf_id: str, signal_name: str, payload: dict) -> None:
        signalled.append((wf_id, signal_name, payload))

    ledger = CF.DurableFeedLedger(tmp_path / "feed_ledger.json")
    order = {
        "card_key": "PLT-266",
        "order_path": "orders/plt-266.md",
        "attempt_key": "PLT-266:abcdef123456",
        "task_id": "task-266",
    }
    res = CF.enqueue_order_to_chief(
        "PLT",
        order,
        signaller=_ok_signaller,
        ledger=ledger,
    )
    assert res["enqueued"] is True
    assert len(signalled) == 1
    assert signalled[0][0] == "chief-PLT"
    assert signalled[0][1] == "enqueue"
    assert signalled[0][2]["card_key"] == "PLT-266"
    assert signalled[0][2]["task_id"] == "task-266"
    assert ledger.is_seen(card_key="PLT-266", attempt_key="PLT-266:abcdef123456") is True

    # Signal failure must raise and NOT mark enqueued=True
    def _boom_signaller(wf_id: str, signal_name: str, payload: dict) -> None:
        raise RuntimeError("temporal signal failed")

    with pytest.raises(RuntimeError, match="temporal signal failed"):
        CF.enqueue_order_to_chief("PLT", order, signaller=_boom_signaller, ledger=CF.DurableFeedLedger(tmp_path / "l2.json"))


def test_real_board_query_idle_and_fail_closed_when_unreadable(tmp_path):
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()

    # Idle board (running=0, queued=[])
    b_idle = CF.inspect_chief_board(
        "PLT",
        board_querier=lambda wf_id: {"running": 0, "queued": [], "vm_dispatches": [{"card_key": "PLT-265", "attempt_key": "PLT-265:aaa"}]},
        hold_dir=hold_dir,
    )
    assert b_idle["idle"] is True
    assert b_idle["running"] == 0 and b_idle["queued"] == 0
    assert "PLT-265" in b_idle["seen_card_keys"]

    # Busy board
    b_busy = CF.inspect_chief_board(
        "PLT",
        board_querier=lambda wf_id: {"running": 1, "queued": ["PLT-266"], "vm_dispatches": []},
        hold_dir=hold_dir,
    )
    assert b_busy["idle"] is False

    # Unreadable board -> fail closed (idle=False, board_unreadable=True)
    def _broken_query(wf_id: str) -> dict:
        raise RuntimeError("workflow not found")

    b_err = CF.inspect_chief_board("PLT", board_querier=_broken_query, hold_dir=hold_dir)
    assert b_err["idle"] is False
    assert b_err["board_unreadable"] is True


def test_durable_dedupe_skips_finished_and_reaches_plt_266(tmp_path):
    orders = tmp_path / "orders"
    orders.mkdir()
    o1 = orders / "01-plt-265.md"
    o1.write_text("ORDERS v2\nCard: PLT-265\nFamily: PLT\n", encoding="utf-8")
    o2 = orders / "02-plt-266.md"
    o2.write_text("ORDERS v2\nCard: PLT-266\nFamily: PLT\n", encoding="utf-8")
    sha1 = hashlib.sha256(o1.read_bytes()).hexdigest()
    sha2 = hashlib.sha256(o2.read_bytes()).hexdigest()
    approvals = tmp_path / "approvals.json"
    approvals.write_text(
        json.dumps({"PLT-265": {"order_sha256": sha1}, "PLT-266": {"order_sha256": sha2}}),
        encoding="utf-8",
    )

    ledger = CF.DurableFeedLedger(tmp_path / "ledger.json")
    ledger.record(card_key="PLT-265", attempt_key=f"PLT-265:{sha1[:12]}")

    # Reloaded ledger after restart still skips PLT-265 and selects PLT-266
    ledger2 = CF.DurableFeedLedger(tmp_path / "ledger.json")
    nxt = CF.find_next_approved_order_for_family(
        "PLT",
        orders_dir=orders,
        approvals_path=approvals,
        seen_attempt_keys=ledger2.seen_attempt_keys(),
        seen_card_keys=ledger2.seen_card_keys(),
    )
    assert nxt is not None and nxt["card_key"] == "PLT-266"


def test_ba_mvp_iteration_writes_card_and_order_for_gate_a_no_self_approve_and_1_pending(tmp_path):
    ba_refs = tmp_path / "ba-refs.yaml"
    ba_refs.write_text("families:\n  PLT:\n    repo: COPUR/chief-orchestrator\n    ba_role: business-architect\n", encoding="utf-8")
    intake_dir = tmp_path / "intake"
    intake_dir.mkdir()
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}", encoding="utf-8")

    r1 = CF.generate_ba_mvp_iteration(
        family="PLT",
        ba_refs_path=ba_refs,
        intake_dir=intake_dir,
    )
    assert r1["status"] == "submitted_to_gate_a"
    assert r1["UseCaseId"] == "unmapped"
    assert pathlib.Path(r1["order_path"]).is_file()
    assert pathlib.Path(r1["card_path"]).is_file()
    # Must NEVER self-approve
    assert json.loads(approvals.read_text(encoding="utf-8")) == {}

    # Second call while 1 pending BA draft exists -> max 1 pending/family
    r2 = CF.generate_ba_mvp_iteration(
        family="PLT",
        ba_refs_path=ba_refs,
        intake_dir=intake_dir,
    )
    assert r2["status"] == "pending_ba_draft_exists"

    # Missing BA refs config -> explicit error
    with pytest.raises(FileNotFoundError):
        CF.generate_ba_mvp_iteration(
            family="PLT",
            ba_refs_path=tmp_path / "missing-ba-refs.yaml",
            intake_dir=intake_dir,
        )


# ---- Rework 1: Workflow-level Temporal time-skipping regression tests (never live agentops / never live Kaneo) ----


def _write_approved_order(orders_dir: pathlib.Path, approvals: dict, filename: str, content: str, *, approval_meta: dict | None = None) -> tuple[pathlib.Path, str]:
    p = orders_dir / filename
    p.write_text(content, encoding="utf-8")
    sha = hashlib.sha256(p.read_bytes()).hexdigest()
    meta = {"order_sha256": sha}
    if approval_meta:
        meta.update(approval_meta)
    approvals[filename] = meta
    return p, sha


def test_workflow_signals_chief_workflow_enqueue_and_records_on_board(tmp_path, monkeypatch):
    import asyncio
    import concurrent.futures
    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import workflows as WF

    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals: dict = {}
    order_path, sha = _write_approved_order(
        orders_dir,
        approvals,
        "01-plt-266.md",
        "ORDERS v2\nCard: PLT-266\nFamily: PLT\nRepository: COPUR/chief-orchestrator\nTaskId: task-266\n",
    )
    approvals_path.write_text(json.dumps(approvals), encoding="utf-8")

    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals_path))
    monkeypatch.setenv("CHIEF_FEED_HOLD_DIR", str(hold_dir))
    monkeypatch.setattr(CF.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    monkeypatch.setattr(WF.workflow, "upsert_search_attributes", lambda *a, **kw: None)

    dispatched: list[dict] = []

    @activity.defn(name="dispatch_vm_chief_order")
    def _fake_vm_dispatch(cfg, family, order_p, card_key="", attempt_key="", conversation_id=None, task_id="") -> dict:
        rec = {
            "mode": "vm_dispatch",
            "family": family,
            "order": order_p,
            "card_key": card_key,
            "attempt_key": attempt_key,
            "task_id": task_id,
            "status": "ok",
        }
        dispatched.append(rec)
        return rec

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async def _connect():
                return env.client

            monkeypatch.setattr(CF._client_mod, "connect", _connect)
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
            async with Worker(
                env.client,
                task_queue="chief-plt-rework",
                workflows=[WF.ChiefWorkflow, CF.ChiefFeedWorkflow, CF.BaMvpIterationWorkflow],
                activities=[
                    CF.chief_feed_inspect_board,
                    CF.chief_feed_next_approved_order,
                    CF.chief_feed_enqueue_order,
                    CF.ba_mvp_iteration_generate,
                    _fake_vm_dispatch,
                ],
                activity_executor=ex,
            ):
                chief_handle = await env.client.start_workflow(
                    WF.ChiefWorkflow.run,
                    {"chief": "PLT", "wip": 1, "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}},
                    id="chief-PLT",
                    task_queue="chief-plt-rework",
                )
                res = await env.client.execute_workflow(
                    CF.ChiefFeedWorkflow.run,
                    {"family": "PLT", "paused": False},
                    id="/plt/orchestrator/chief-feed/v01/PLT-w1",
                    task_queue="chief-plt-rework",
                )
                assert res["branch"] == "dispatch"
                assert res["idle"] is True
                assert res["next_card"] == "PLT-266"
                assert res["last_dispatch"] == f"PLT-266:{sha[:12]}"

                # Wait briefly for ChiefWorkflow to process the enqueued signal and record vm_dispatches
                for _ in range(30):
                    board = await chief_handle.query("board")
                    if board["vm_dispatches"]:
                        break
                    await asyncio.sleep(0.05)

                board = await chief_handle.query("board")
                assert len(board["vm_dispatches"]) == 1
                assert board["vm_dispatches"][0]["card_key"] == "PLT-266"
                assert board["vm_dispatches"][0]["order"] == str(order_path)
                assert board["vm_dispatches"][0]["attempt_key"] == f"PLT-266:{sha[:12]}"
                assert board["vm_dispatches"][0]["task_id"] == "task-266"
                await chief_handle.cancel()

    asyncio.run(_run())


def test_workflow_skips_board_vm_dispatches_across_runs_even_with_empty_ledger(tmp_path, monkeypatch):
    import asyncio
    import concurrent.futures
    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import workflows as WF

    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    features_dir = tmp_path / "features"
    features_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals: dict = {}
    o_den, sha_den = _write_approved_order(
        orders_dir,
        approvals,
        "01-den-128.md",
        "ORDERS v2\nCard: DEN-128\nFamily: DEN\nRepository: COPUR/daily-ev-news-agent\n",
    )
    approvals_path.write_text(json.dumps(approvals), encoding="utf-8")

    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals_path))
    monkeypatch.setenv("CHIEF_FEED_HOLD_DIR", str(hold_dir))
    monkeypatch.setenv("CHIEF_FEED_BA_FEATURES_DIR", str(features_dir))
    monkeypatch.setattr(CF.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    monkeypatch.setattr(WF.workflow, "upsert_search_attributes", lambda *a, **kw: None)

    dispatches: list[str] = []
    ba_kaneo_calls: list[dict] = []

    @activity.defn(name="dispatch_vm_chief_order")
    def _fake_vm_dispatch(cfg, family, order_p, card_key="", attempt_key="", conversation_id=None, task_id="") -> dict:
        dispatches.append(card_key)
        return {"mode": "vm_dispatch", "family": family, "order": order_p, "card_key": card_key, "attempt_key": attempt_key, "status": "ok"}

    def _fake_kaneo(family: str, project: str, title: str, description: str) -> dict:
        ba_kaneo_calls.append({"family": family, "project": project})
        return {"card_key": f"{project}-901", "task_id": "t-den-901"}

    CF.set_chief_feed_runtime_hooks(kaneo_creator=_fake_kaneo)
    try:
        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                async def _connect():
                    return env.client

                monkeypatch.setattr(CF._client_mod, "connect", _connect)
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
                async with Worker(
                    env.client,
                    task_queue="chief-den-rework",
                    workflows=[WF.ChiefWorkflow, CF.ChiefFeedWorkflow, CF.BaMvpIterationWorkflow],
                    activities=[
                        CF.chief_feed_inspect_board,
                        CF.chief_feed_next_approved_order,
                        CF.chief_feed_enqueue_order,
                        CF.ba_mvp_iteration_generate,
                        _fake_vm_dispatch,
                    ],
                    activity_executor=ex,
                ):
                    chief_handle = await env.client.start_workflow(
                        WF.ChiefWorkflow.run,
                        {"chief": "DEN", "wip": 1, "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}},
                        id="chief-DEN",
                        task_queue="chief-den-rework",
                    )
                    # Seed board vm_dispatches via a prior dispatch of DEN-128
                    await chief_handle.signal(
                        "enqueue",
                        {"card_key": "DEN-128", "order_path": str(o_den), "attempt_key": f"DEN-128:{sha_den[:12]}", "task_id": ""},
                    )
                    for _ in range(30):
                        b = await chief_handle.query("board")
                        if b["vm_dispatches"] and b["running"] == 0 and not b["queued"]:
                            break
                        await asyncio.sleep(0.05)

                    # Durable ledger file does NOT exist (empty on first deploy)
                    assert not (hold_dir / "chief-feed-ledger.json").exists()
                    assert dispatches == ["DEN-128"]

                    # New ChiefFeedWorkflow run must skip DEN-128 from board vm_dispatches (0 new dispatches)
                    res = await env.client.execute_workflow(
                        CF.ChiefFeedWorkflow.run,
                        {"family": "DEN", "paused": False},
                        id="/plt/orchestrator/chief-feed/v01/DEN-empty-ledger",
                        task_queue="chief-den-rework",
                    )
                    assert res["next_card"] != "DEN-128"
                    assert dispatches == ["DEN-128"]
                    await chief_handle.cancel()

        asyncio.run(_run())
    finally:
        CF.clear_chief_feed_runtime_hooks()


def test_workflow_skips_finished_and_config_held_orders_to_dispatch_plt_266(tmp_path, monkeypatch):
    import asyncio
    import concurrent.futures
    from temporalio import activity
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import workflows as WF

    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals: dict = {}

    o_fin, sha_fin = _write_approved_order(
        orders_dir,
        approvals,
        "00-plt-264.md",
        "ORDERS v2\nCard: PLT-264\nFamily: PLT\nRepository: COPUR/chief-orchestrator\n",
    )
    _write_approved_order(
        orders_dir,
        approvals,
        "01-aoui-7.md",
        "Do not start until the spec PR and blockers are merged.\n\nORDERS v2\nCard: AOUI-7\nFamily: PLT\n",
    )
    _write_approved_order(
        orders_dir,
        approvals,
        "02-aoui-8.md",
        "ORDERS v2\nCard: AOUI-8\nFamily: PLT\n",
        approval_meta={"note": "Approved, not dispatched: waits for the spec PR and blockers"},
    )
    _write_approved_order(
        orders_dir,
        approvals,
        "03-aoui-9.md",
        "ORDERS v2\nCard: AOUI-9\nFamily: PLT\n",
    )
    _write_approved_order(
        orders_dir,
        approvals,
        "04-plt-266.md",
        "ORDERS v2\nCard: PLT-266\nFamily: PLT\nRepository: COPUR/chief-orchestrator\n",
    )
    approvals_path.write_text(json.dumps(approvals), encoding="utf-8")

    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals_path))
    monkeypatch.setenv("CHIEF_FEED_HOLD_DIR", str(hold_dir))
    monkeypatch.setenv("CHIEF_FEED_HELD_CARDS", "AOUI-9")
    monkeypatch.setattr(CF.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    monkeypatch.setattr(WF.workflow, "upsert_search_attributes", lambda *a, **kw: None)

    dispatches: list[str] = []

    @activity.defn(name="dispatch_vm_chief_order")
    def _fake_vm_dispatch(cfg, family, order_p, card_key="", attempt_key="", conversation_id=None, task_id="") -> dict:
        dispatches.append(card_key)
        return {"mode": "vm_dispatch", "family": family, "order": order_p, "card_key": card_key, "attempt_key": attempt_key, "status": "ok"}

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async def _connect():
                return env.client

            monkeypatch.setattr(CF._client_mod, "connect", _connect)
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
            async with Worker(
                env.client,
                task_queue="chief-plt-held",
                workflows=[WF.ChiefWorkflow, CF.ChiefFeedWorkflow, CF.BaMvpIterationWorkflow],
                activities=[
                    CF.chief_feed_inspect_board,
                    CF.chief_feed_next_approved_order,
                    CF.chief_feed_enqueue_order,
                    CF.ba_mvp_iteration_generate,
                    _fake_vm_dispatch,
                ],
                activity_executor=ex,
            ):
                chief_handle = await env.client.start_workflow(
                    WF.ChiefWorkflow.run,
                    {"chief": "PLT", "wip": 1, "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}},
                    id="chief-PLT",
                    task_queue="chief-plt-held",
                )
                # Record PLT-264 as already finished on board
                await chief_handle.signal(
                    "enqueue",
                    {"card_key": "PLT-264", "order_path": str(o_fin), "attempt_key": f"PLT-264:{sha_fin[:12]}", "task_id": ""},
                )
                for _ in range(30):
                    b = await chief_handle.query("board")
                    if b["vm_dispatches"] and b["running"] == 0 and not b["queued"]:
                        break
                    await asyncio.sleep(0.05)

                res = await env.client.execute_workflow(
                    CF.ChiefFeedWorkflow.run,
                    {"family": "PLT", "paused": False},
                    id="/plt/orchestrator/chief-feed/v01/PLT-held",
                    task_queue="chief-plt-held",
                )
                assert res["branch"] == "dispatch"
                assert res["next_card"] == "PLT-266"

                for _ in range(30):
                    b = await chief_handle.query("board")
                    if len(b["vm_dispatches"]) >= 2:
                        break
                    await asyncio.sleep(0.05)
                assert dispatches == ["PLT-264", "PLT-266"]
                await chief_handle.cancel()

    asyncio.run(_run())


def test_workflow_unreadable_board_fails_closed_with_zero_dispatches_and_zero_ba(tmp_path, monkeypatch):
    import asyncio
    import concurrent.futures
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals: dict = {}
    _write_approved_order(
        orders_dir,
        approvals,
        "01-opf-60.md",
        "ORDERS v2\nCard: OPF-60\nFamily: OPF\nRepository: COPUR/OPF_Agentive_Platform_V4\n",
    )
    approvals_path.write_text(json.dumps(approvals), encoding="utf-8")

    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals_path))
    monkeypatch.setenv("CHIEF_FEED_HOLD_DIR", str(hold_dir))
    monkeypatch.setattr(CF.workflow, "upsert_search_attributes", lambda *a, **kw: None)

    enqueue_calls: list[dict] = []
    ba_calls: list[dict] = []

    def _broken_board_querier(wf_id: str) -> dict:
        raise RuntimeError(f"chief workflow unreachable: {wf_id}")

    CF.set_chief_feed_runtime_hooks(
        board_querier=_broken_board_querier,
        signaller=lambda wf, sig, pl: enqueue_calls.append(pl),
        kaneo_creator=lambda **kw: ba_calls.append(kw) or {"card_key": "OPF-999", "task_id": "t"},
    )
    try:
        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
                async with Worker(
                    env.client,
                    task_queue="chief-opf-unreadable",
                    workflows=[CF.ChiefFeedWorkflow, CF.BaMvpIterationWorkflow],
                    activities=[
                        CF.chief_feed_inspect_board,
                        CF.chief_feed_next_approved_order,
                        CF.chief_feed_enqueue_order,
                        CF.ba_mvp_iteration_generate,
                    ],
                    activity_executor=ex,
                ):
                    res = await env.client.execute_workflow(
                        CF.ChiefFeedWorkflow.run,
                        {"family": "OPF", "paused": False},
                        id="/plt/orchestrator/chief-feed/v01/OPF-unreadable",
                        task_queue="chief-opf-unreadable",
                    )
                    assert res["idle"] is False
                    assert res["branch"] == "none"
                    assert res["next_card"] == ""
                    assert enqueue_calls == []
                    assert ba_calls == []

        asyncio.run(_run())
    finally:
        CF.clear_chief_feed_runtime_hooks()


def test_workflow_empty_backlog_generates_real_ba_gherkin_kaneo_and_gate_a_once_per_family(tmp_path, monkeypatch):
    import asyncio
    import concurrent.futures
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import gate_a_automation as GA, gate_a_worker as GAW, workflows as WF

    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    features_dir = tmp_path / "features"
    features_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals_path.write_text("{}", encoding="utf-8")

    # Intentionally chdir outside repo root to verify config/ba-choreography-refs.yaml resolves via config.py
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CHIEF_FEED_BA_REFS_PATH", raising=False)
    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals_path))
    monkeypatch.setenv("CHIEF_FEED_HOLD_DIR", str(hold_dir))
    monkeypatch.setenv("CHIEF_FEED_BA_FEATURES_DIR", str(features_dir))
    monkeypatch.setattr(CF.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    monkeypatch.setattr(WF.workflow, "upsert_search_attributes", lambda *a, **kw: None)

    created_kaneo: list[dict] = []

    def _fake_kaneo(family: str, project: str, title: str, description: str) -> dict:
        created_kaneo.append({"family": family, "project": project, "title": title})
        return {"card_key": f"{project}-{100 + len(created_kaneo)}", "task_id": f"task-lend-{len(created_kaneo)}"}

    CF.set_chief_feed_runtime_hooks(kaneo_creator=_fake_kaneo)
    try:
        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                async def _connect():
                    return env.client

                monkeypatch.setattr(CF._client_mod, "connect", _connect)
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
                async with Worker(
                    env.client,
                    task_queue="chief-lend-ba",
                    workflows=[WF.ChiefWorkflow, CF.ChiefFeedWorkflow, CF.BaMvpIterationWorkflow],
                    activities=[
                        CF.chief_feed_inspect_board,
                        CF.chief_feed_next_approved_order,
                        CF.chief_feed_enqueue_order,
                        CF.ba_mvp_iteration_generate,
                    ],
                    activity_executor=ex,
                ):
                    chief_handle = await env.client.start_workflow(
                        WF.ChiefWorkflow.run,
                        {"chief": "LEND", "wip": 1, "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}},
                        id="chief-LEND",
                        task_queue="chief-lend-ba",
                    )

                    # Tick 1: generates Gherkin feature, Kaneo card, companion card.md, and ORDERS v2 order with Card: line
                    r1 = await env.client.execute_workflow(
                        CF.ChiefFeedWorkflow.run,
                        {"family": "LEND", "paused": False},
                        id="/plt/orchestrator/chief-feed/v01/LEND-ba-1",
                        task_queue="chief-lend-ba",
                    )
                    assert r1["branch"] == "ba-iteration"
                    assert r1["next_card"] == "LEND-101"
                    assert len(created_kaneo) == 1
                    assert created_kaneo[0]["project"] == "LEND"

                    order_files = [p for p in orders_dir.glob("*.md") if not p.name.endswith(".card.md")]
                    card_files = list(orders_dir.glob("*.card.md"))
                    feature_files = list(features_dir.rglob("*.feature"))
                    assert len(order_files) == 1
                    assert len(card_files) == 1
                    assert len(feature_files) == 1

                    # Generated order must parse cleanly in Gate A and pass COSMIC sizing check
                    order_sha = hashlib.sha256(order_files[0].read_bytes()).hexdigest()
                    draft = GAW._parse_draft_file(order_files[0], order_sha)
                    assert draft is not None and draft.card_key == "LEND-101"
                    sizing = GA.check_card_sizing_estimate(draft.card_text)
                    assert sizing["ok"] is True, sizing
                    assert "unmapped - Gate A to assign" in order_files[0].read_text(encoding="utf-8")
                    # Never self-approve
                    assert json.loads(approvals_path.read_text(encoding="utf-8")) == {}

                    # Tick 2 before Gate A evaluates: detects pending item, creates 0 duplicates
                    r2 = await env.client.execute_workflow(
                        CF.ChiefFeedWorkflow.run,
                        {"family": "LEND", "paused": False},
                        id="/plt/orchestrator/chief-feed/v01/LEND-ba-2",
                        task_queue="chief-lend-ba",
                    )
                    assert r2["branch"] == "ba-iteration"
                    assert len(created_kaneo) == 1
                    assert len([p for p in orders_dir.glob("*.md") if not p.name.endswith(".card.md")]) == 1
                    assert len(list(features_dir.rglob("*.feature"))) == 1
                    await chief_handle.cancel()

        asyncio.run(_run())
    finally:
        CF.clear_chief_feed_runtime_hooks()


def test_workflow_ba_fallback_failure_reports_explicit_failure_and_leaves_no_partial_order(tmp_path, monkeypatch):
    import asyncio
    import concurrent.futures
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import workflows as WF

    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    features_dir = tmp_path / "features"
    features_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals_path.write_text("{}", encoding="utf-8")

    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals_path))
    monkeypatch.setenv("CHIEF_FEED_HOLD_DIR", str(hold_dir))
    monkeypatch.setenv("CHIEF_FEED_BA_FEATURES_DIR", str(features_dir))
    monkeypatch.setattr(CF.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    monkeypatch.setattr(WF.workflow, "upsert_search_attributes", lambda *a, **kw: None)

    def _failing_kaneo(family: str, project: str, title: str, description: str) -> dict:
        raise RuntimeError("kaneo create_task HTTP 503")

    CF.set_chief_feed_runtime_hooks(kaneo_creator=_failing_kaneo)
    try:
        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                async def _connect():
                    return env.client

                monkeypatch.setattr(CF._client_mod, "connect", _connect)
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=4)
                async with Worker(
                    env.client,
                    task_queue="chief-con-ba-fail",
                    workflows=[WF.ChiefWorkflow, CF.ChiefFeedWorkflow, CF.BaMvpIterationWorkflow],
                    activities=[
                        CF.chief_feed_inspect_board,
                        CF.chief_feed_next_approved_order,
                        CF.chief_feed_enqueue_order,
                        CF.ba_mvp_iteration_generate,
                    ],
                    activity_executor=ex,
                ):
                    chief_handle = await env.client.start_workflow(
                        WF.ChiefWorkflow.run,
                        {"chief": "CON", "wip": 1, "vm_dispatch_cfg": {"vm_dispatch": {"enabled": True}}},
                        id="chief-CON",
                        task_queue="chief-con-ba-fail",
                    )

                    # Case 1: Failing fake Kaneo tracker call
                    r1 = await env.client.execute_workflow(
                        CF.ChiefFeedWorkflow.run,
                        {"family": "CON", "paused": False},
                        id="/plt/orchestrator/chief-feed/v01/CON-fail-kaneo",
                        task_queue="chief-con-ba-fail",
                    )
                    assert r1["ba_status"] == "failed"
                    assert r1["branch"] != "ba-iteration"
                    assert list(orders_dir.glob("*.md")) == []

                    # Case 2: Missing BA refs file
                    r2 = await env.client.execute_workflow(
                        CF.ChiefFeedWorkflow.run,
                        {"family": "CON", "paused": False, "ba_refs_path": str(tmp_path / "does-not-exist.yaml")},
                        id="/plt/orchestrator/chief-feed/v01/CON-fail-refs",
                        task_queue="chief-con-ba-fail",
                    )
                    assert r2["ba_status"] == "failed"
                    assert r2["branch"] != "ba-iteration"
                    assert list(orders_dir.glob("*.md")) == []
                    await chief_handle.cancel()

        asyncio.run(_run())
    finally:
        CF.clear_chief_feed_runtime_hooks()


def test_create_kaneo_ba_card_config_driven_and_secret_redacted(tmp_path, monkeypatch):
    from orchestrator import config as CFG

    # Synthetic credential built at runtime via concatenation (no literal secret pattern)
    synth_key = "fake" + "-" + "kaneo" + "-" + "cred" + "-" + "001"
    env_file = tmp_path / "kaneo.env"
    env_file.write_text(f"KANEO_API_KEY={synth_key}\n", encoding="utf-8")

    env_cfg = CFG.chief_feed_env(
        {
            "CHIEF_FEED_KANEO_BASE_URL": "http://127.0.0.1:5173/",
            "CHIEF_FEED_KANEO_ENV_FILE": str(env_file),
            "CHIEF_FEED_KANEO_PROJECT_MAP": "LEND=proj-lend-01,CON=proj-con-01",
        }
    )
    assert env_cfg["kaneo_project_map"]["LEND"] == "proj-lend-01"
    # Also verify JSON format project map override
    env_cfg_json = CFG.chief_feed_env({"CHIEF_FEED_KANEO_PROJECT_MAP": '{"LEND": "proj-lend-json"}'})
    assert env_cfg_json["kaneo_project_map"]["LEND"] == "proj-lend-json"

    captured: list[tuple[str, str, dict, dict]] = []

    def _ok_transport(method: str, url: str, body: dict, headers: dict) -> tuple[int, dict]:
        captured.append((method, url, body, headers))
        return 201, {"id": "task-42", "number": 42}

    created = CF.create_kaneo_ba_card(
        family="LEND",
        project="LEND",
        title="LEND BA MVP Iteration",
        description="Spec chain",
        env_cfg=env_cfg,
        transport=_ok_transport,
    )
    assert created == {"card_key": "LEND-42", "task_id": "task-42", "project": "LEND"}
    assert captured[0][0] == "POST"
    assert captured[0][1] == "http://127.0.0.1:5173/api/task/proj-lend-01"
    assert captured[0][3]["x-api-key"] == synth_key

    # Error redaction: secret must NEVER appear in exception message
    def _leaking_transport(method: str, url: str, body: dict, headers: dict) -> tuple[int, dict]:
        raise RuntimeError(f"upstream failed with key {synth_key}")

    with pytest.raises(RuntimeError) as exc_info:
        CF.create_kaneo_ba_card(
            family="LEND",
            project="LEND",
            title="t",
            description="d",
            env_cfg=env_cfg,
            transport=_leaking_transport,
        )
    assert synth_key not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)

    # Missing project id -> ValueError
    with pytest.raises(ValueError, match="not configured"):
        CF.create_kaneo_ba_card(family="UNKNOWN", project="UNKNOWN", title="t", description="d", env_cfg=env_cfg, transport=_ok_transport)

    # Missing API credentials -> RuntimeError
    no_cred_cfg = {**env_cfg, "kaneo_api_key": "", "kaneo_env_file": str(tmp_path / "missing.env")}
    with pytest.raises(RuntimeError, match="credentials"):
        CF.create_kaneo_ba_card(family="LEND", project="LEND", title="t", description="d", env_cfg=no_cred_cfg, transport=_ok_transport)

    # Non-200 HTTP status and missing card number -> RuntimeError
    with pytest.raises(RuntimeError, match="HTTP 500"):
        CF.create_kaneo_ba_card(family="LEND", project="LEND", title="t", description="d", env_cfg=env_cfg, transport=lambda *a: (500, {}))
    with pytest.raises(RuntimeError, match="missing card number"):
        CF.create_kaneo_ba_card(family="LEND", project="LEND", title="t", description="d", env_cfg=env_cfg, transport=lambda *a: (200, {"id": "x"}))


def test_config_driven_hold_release_missing_hold_dir_and_board_history_variants(tmp_path, monkeypatch):
    import asyncio
    from orchestrator import config as CFG

    # Missing hold_dir fails closed as held
    missing_hold = tmp_path / "missing-locks"
    b_missing = CF.inspect_chief_board("PLT", board_querier=lambda wf: {"running": 0, "queued": []}, hold_dir=missing_hold)
    assert b_missing["held"] is True
    assert b_missing["idle"] is False

    # Board normalization handles dict entries in queued/running and attempt_key fallback
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    b_rich = CF.inspect_chief_board(
        "OPF",
        board_querier=lambda wf: {
            "running": [{"card_key": "OPF-58"}],
            "queued": [{"attempt_key": "OPF-59:deadbeef1234"}],
            "vm_dispatches": [{"card": "MSF-38", "status": "failed"}, {"attempt_key": "OPF-57:111122223333"}],
        },
        hold_dir=hold_dir,
    )
    assert b_rich["idle"] is False
    assert {"OPF-58", "OPF-59", "MSF-38", "OPF-57"} <= set(b_rich["seen_card_keys"])
    assert "OPF-59:deadbeef1234" in b_rich["seen_attempt_keys"]

    # Explicit released_cards overrides config holds (no hardcoded IDs)
    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals: dict = {}
    _write_approved_order(
        orders_dir,
        approvals,
        "01-custom-1.md",
        "> - Do not start until blockers land\nORDERS v2\nCard: CUSTOM-1\nFamily: PLT\n",
        approval_meta={"held": True, "note": "waits for dependency"},
    )
    approvals_path.write_text(json.dumps(approvals), encoding="utf-8")

    # Held by default
    assert (
        CF.find_next_approved_order_for_family(
            "PLT",
            orders_dir=orders_dir,
            approvals_path=approvals_path,
            hold_dir=hold_dir,
        )
        is None
    )
    # Released via config
    released = CF.find_next_approved_order_for_family(
        "PLT",
        orders_dir=orders_dir,
        approvals_path=approvals_path,
        hold_dir=hold_dir,
        released_cards=("CUSTOM-1",),
    )
    assert released is not None and released["card_key"] == "CUSTOM-1"

    # Runtime hooks getter + 1-arg chief_feed_next_approved_order fallback queries board directly
    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals_path))
    monkeypatch.setenv("CHIEF_FEED_HOLD_DIR", str(hold_dir))
    monkeypatch.setenv("CHIEF_FEED_RELEASED_CARDS", "CUSTOM-1")
    CF.set_chief_feed_runtime_hooks(board_querier=lambda wf: {"running": 0, "queued": [], "vm_dispatches": [{"card_key": "CUSTOM-1", "status": "ok"}]})
    try:
        assert "board_querier" in CF.get_chief_feed_runtime_hooks()
        # Because CUSTOM-1 is in board vm_dispatches, 1-arg activity fallback skips it even with empty ledger
        assert asyncio.run(CF.chief_feed_next_approved_order("PLT")) is None
    finally:
        CF.clear_chief_feed_runtime_hooks()

    # Pipe-separated config parsing
    c_pipe = CFG.chief_feed_env({"CHIEF_FEED_ORDER_HOLD_PREFIXES": "Do not start until|HOLD:"})
    assert c_pipe["order_hold_prefixes"] == ("Do not start until", "HOLD:")


def test_lend_ba_fallback_via_prod_config_resolves_elms_and_writes_gate_a_artifacts(tmp_path, monkeypatch):
    from orchestrator import config as CFG, gate_a_automation as GA, gate_a_worker as GAW

    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    features_dir = tmp_path / "features"
    features_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    approvals_path.write_text("{}", encoding="utf-8")

    synth_key = "fake" + "-" + "prod" + "-" + "kaneo" + "-" + "002"
    monkeypatch.delenv("CHIEF_FEED_BA_REFS_PATH", raising=False)
    monkeypatch.delenv("CHIEF_FEED_KANEO_PROJECT_MAP", raising=False)
    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals_path))
    monkeypatch.setenv("CHIEF_FEED_BA_FEATURES_DIR", str(features_dir))
    monkeypatch.setenv("CHIEF_FEED_KANEO_API_KEY", synth_key)

    requests_seen: list[tuple[str, str, dict]] = []

    def _fake_transport(method: str, url: str, body: dict, headers: dict) -> tuple[int, dict]:
        requests_seen.append((method, url, body))
        return 201, {"id": "task-elms-201", "number": 201}

    orig_create = CF.create_kaneo_ba_card
    monkeypatch.setattr(CF, "create_kaneo_ba_card", lambda **kw: orig_create(**kw, transport=_fake_transport))

    elms_pid = CFG.chief_feed_env()["kaneo_project_map"]["ELMS"]
    r1 = CF.ba_mvp_iteration_generate({"family": "LEND"})
    assert r1["status"] == "submitted_to_gate_a", r1
    assert r1["route_via_gate_a"] is True
    assert r1["card_key"] == "ELMS-201"
    assert len(requests_seen) == 1
    assert requests_seen[0][1].endswith(f"/api/task/{elms_pid}")

    order_path = pathlib.Path(r1["order_path"])
    card_path = pathlib.Path(r1["card_path"])
    feat_path = pathlib.Path(r1["feature_path"])
    assert order_path.is_file() and card_path.is_file() and feat_path.is_file()
    assert "Family: LEND" in order_path.read_text(encoding="utf-8")
    draft = GAW._parse_draft_file(order_path, hashlib.sha256(order_path.read_bytes()).hexdigest())
    assert draft is not None and draft.card_key == "ELMS-201"
    assert GA.check_card_sizing_estimate(draft.card_text)["ok"] is True
    assert json.loads(approvals_path.read_text(encoding="utf-8")) == {}

    # Second tick before Gate A evaluates -> pending_ba_draft_exists, 0 duplicate Kaneo calls
    r2 = CF.ba_mvp_iteration_generate({"family": "LEND"})
    assert r2["status"] == "pending_ba_draft_exists"
    assert len(requests_seen) == 1

    # Env override remaps ELMS project ID without code changes
    monkeypatch.setenv("CHIEF_FEED_KANEO_PROJECT_MAP", "ELMS=custom-elms-proj-99")
    assert CFG.chief_feed_env()["kaneo_project_map"]["ELMS"] == "custom-elms-proj-99"


def test_all_ba_choreography_families_resolve_to_configured_kaneo_project(monkeypatch):
    import yaml
    from orchestrator import config as CFG

    monkeypatch.delenv("CHIEF_FEED_BA_REFS_PATH", raising=False)
    monkeypatch.delenv("CHIEF_FEED_KANEO_PROJECT_MAP", raising=False)
    env_cfg = CFG.chief_feed_env()
    refs = yaml.safe_load(pathlib.Path(env_cfg["ba_refs_path"]).read_text(encoding="utf-8"))
    pmap = env_cfg["kaneo_project_map"]
    assert refs.get("families")
    for fam, meta in refs["families"].items():
        proj = str(meta.get("kaneo_project") or "").strip().upper()
        assert proj and pmap.get(proj), f"family {fam} kaneo_project {proj!r} not in configured kaneo_project_map"

    with pytest.raises(ValueError, match="not configured"):
        CF.create_kaneo_ba_card(family="UNCONF", project="UNCONF", title="t", description="d", env_cfg=env_cfg)
