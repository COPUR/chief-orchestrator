"""Unit tests for per-module >=85% coverage gate (UC-PLT-02): batch 2 (4 medium modules)."""
from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


# 1. accworker.py
def test_accworker_start_and_stop(tmp_path, monkeypatch):
    from orchestrator import accworker, config

    c = config.load()
    c["paths"]["var_dir"] = str(tmp_path)
    c["acceptance"]["worker_start_wait_s"] = 0.05

    # start when already running
    pf = accworker.pidfile(c, owner="t1")
    pf.write_text("42424\n")
    q = config.acceptance_queue(c)
    monkeypatch.setattr(accworker, "alive", lambda pid: True)
    monkeypatch.setattr(accworker, "process_queue", lambda pid: q)
    assert accworker.start(c, owner="t1") == 42424

    # start fresh subprocess (stays alive)
    pf.unlink()
    fake_proc = MagicMock(pid=55555)
    fake_proc.poll.return_value = None
    monkeypatch.setattr(accworker.subprocess, "Popen", MagicMock(return_value=fake_proc))
    monkeypatch.setattr(accworker.time, "sleep", lambda _: None)
    assert accworker.start(c, owner="t1") == 55555

    # start fresh subprocess (exits early -> RuntimeError)
    pf.unlink()
    dead_proc = MagicMock(pid=55556)
    dead_proc.poll.return_value = 1
    monkeypatch.setattr(accworker.subprocess, "Popen", MagicMock(return_value=dead_proc))
    with pytest.raises(RuntimeError):
        accworker.start(c, owner="t1")

    # kill_tracked happy path
    pf.write_text("55555\n")
    killed = []
    alive_seq = iter([True, False])
    monkeypatch.setattr(accworker, "alive", lambda pid: next(alive_seq, False))
    monkeypatch.setattr(accworker.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    assert accworker.stop(c, owner="t1") == 55555
    assert killed and killed[0][0] == 55555


# 2. release_wf.py
def test_release_wf_workflows_and_helpers(monkeypatch):
    from orchestrator import release_wf as RW

    assert RW.package_wf_id("den", "mvp1", "s1") == "den/pkg/mvp1/s1"
    assert RW.lane_wf_id("den", "t1") == "den/lane/t1"

    # BuildPackage.run
    async def fake_exec_act(fn, arg, **kw):
        if fn is RW.rel_build:
            return {"package_id": "p1", "semver": "0.1.0"}
        if fn is RW.rel_regress:
            return {"ok": True}
        return {"verdict": "verified", "against": "0.0.1", "records": [], "rollback": False}

    monkeypatch.setattr(RW.workflow, "execute_activity", fake_exec_act)
    res = asyncio.run(RW.BuildPackage().run({"repo": "den", "mvp": "mvp1", "source_sha": "abc"}))
    assert res["verdict"] == "verified"

    # RepoLane.run (1 ok, 1 error)
    monkeypatch.setattr(RW.workflow, "info", lambda: SimpleNamespace(workflow_id="den/lane/run1"))
    call_n = {"n": 0}
    async def fake_child(fn, arg, **kw):
        call_n["n"] += 1
        if call_n["n"] == 1:
            return {"package_id": "p1"}
        raise RuntimeError("child failed")

    monkeypatch.setattr(RW.workflow, "execute_child_workflow", fake_child)
    lane = asyncio.run(RW.RepoLane().run({"repo": "den", "items": [{"mvp": "m1"}, {"mvp": "m2"}]}))
    assert lane[0]["package_id"] == "p1"
    assert "child failed" in lane[1]["error"]


# 3. intake/service.py
def test_intake_service_cli_commands(monkeypatch):
    from orchestrator.intake import service, worker as iw, mcp
    from orchestrator import config
    from temporalio.client import ScheduleAlreadyRunningError

    c = config.load()
    c["intake"]["sources"]["kaneo"]["enabled"] = True
    c["intake"]["sources"]["kaneo"]["projects"] = ["DEN"]
    monkeypatch.setattr(config, "cfg", lambda reload=False: c)

    # ensure_schedule created + updated + disabled error
    client = MagicMock()
    client.create_schedule = AsyncMock(return_value=None)
    assert asyncio.run(service.ensure_schedule(client, c, "kaneo")) == "created"

    sched_h = MagicMock()
    sched_h.update = AsyncMock(return_value=None)
    client.create_schedule = AsyncMock(side_effect=ScheduleAlreadyRunningError())
    client.get_schedule_handle = MagicMock(return_value=sched_h)
    assert asyncio.run(service.ensure_schedule(client, c, "kaneo")) == "updated"

    with pytest.raises(config.ConfigError):
        asyncio.run(service.ensure_schedule(client, c, "jira"))

    # main: worker, mcp-stdio, poll, schedule, adapters, bad usage
    monkeypatch.setattr(iw, "run", AsyncMock(return_value=None))
    assert service.main(["worker"], out=io.StringIO(), connect=AsyncMock(return_value=client)) == 0

    monkeypatch.setattr(mcp, "main", lambda **kw: 0)
    assert service.main(["mcp-stdio"], out=io.StringIO(), connect=AsyncMock(return_value=client)) == 0

    wf_h = MagicMock()
    wf_h.result = AsyncMock(return_value={"source": "kaneo", "items": []})
    client.start_workflow = AsyncMock(return_value=wf_h)
    buf = io.StringIO()
    assert service.main(["poll", "kaneo"], out=buf, connect=AsyncMock(return_value=client)) == 0
    assert "kaneo" in buf.getvalue()

    buf2 = io.StringIO()
    assert service.main(["schedule", "kaneo"], out=buf2, connect=AsyncMock(return_value=client)) == 0
    assert "updated" in buf2.getvalue()

    buf3 = io.StringIO()
    assert service.main(["adapters"], out=buf3, connect=AsyncMock(return_value=client)) == 0
    assert "registered" in buf3.getvalue()

    assert service.main(["unknown"], out=io.StringIO(), connect=AsyncMock(return_value=client)) == 2


# 4. intake/workflows.py
def test_intake_workflows_paths(monkeypatch):
    from orchestrator.intake import workflows as IW, activities as IA
    from temporalio.exceptions import ChildWorkflowError

    monkeypatch.setattr(IW.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    monkeypatch.setattr(IW.workflow, "info", lambda: SimpleNamespace(task_queue="intake"))
    monkeypatch.setattr(IW.workflow, "uuid4", lambda: SimpleNamespace(hex="1234567890ab"))

    # Duplicate path
    async def act_dup(fn, *args, **kw):
        if fn is IA.intake_normalize:
            return {"id": "i1", "source": "chat"}
        if fn is IA.intake_dedupe:
            return {"outcome": "duplicate"}
        return {}

    monkeypatch.setattr(IW, "act", act_dup)
    wf = IW.IntakeWorkflow()
    r = asyncio.run(wf.run({"item": {}}))
    assert r["state"] == "duplicate"
    assert wf.status()["state"] == "duplicate"

    # Needs refinement path
    async def act_refine(fn, *args, **kw):
        if fn is IA.intake_normalize:
            return {"id": "i2", "source": "chat", "acceptance": "", "kpis": []}
        if fn is IA.intake_dedupe:
            return {"outcome": "new"}
        if fn is IA.intake_lint_gherkin:
            return {"ok": False, "scenarios": 0, "errors": ["missing"]}
        if fn is IA.intake_check_kpis:
            return {"ok": False, "count": 0, "problems": ["none"]}
        if fn is IA.intake_validate:
            return {"status": "needs_refinement", "problems": ["missing"]}
        if fn is IA.intake_mirror_status:
            return [{"action": "recorded"}]
        return {}

    monkeypatch.setattr(IW, "act", act_refine)
    r2 = asyncio.run(IW.IntakeWorkflow().run({"item": {}}))
    assert r2["state"] == "needs_refinement"

    # Ready + record + child + start handoff modes
    async def act_ready(fn, *args, **kw):
        if fn is IA.intake_normalize:
            return {"id": "i3", "source": "chat", "chief": "DEN", "acceptance": "x", "kpis": ["k"]}
        if fn is IA.intake_dedupe:
            return {"outcome": "new"}
        if fn is IA.intake_lint_gherkin:
            return {"ok": True, "scenarios": 1, "errors": []}
        if fn is IA.intake_check_kpis:
            return {"ok": True, "count": 1, "problems": []}
        if fn is IA.intake_validate:
            return {"status": "ready", "problems": []}
        if fn is IA.intake_link_card:
            return {"action": "created", "card_key": "DEN-1"}
        if fn is IA.intake_handoff:
            return {"action": "recorded", "target_queue": "chief-den", "repo": "den"}
        if fn is IA.intake_start_card:
            return {"action": "started", "target_queue": "chief-den", "workflow_id": "wf-1"}
        if fn is IA.intake_mirror_status:
            return [{"action": "mirrored"}]
        return {}

    monkeypatch.setattr(IW, "act", act_ready)
    assert asyncio.run(IW.IntakeWorkflow().run({"item": {}, "handoff_mode": "record"}))["state"] == "handed_off"
    assert asyncio.run(IW.IntakeWorkflow().run({"item": {}, "handoff_mode": "start"}))["state"] == "handed_off"

    monkeypatch.setattr(IW.workflow, "execute_child_workflow", AsyncMock(return_value={"state": "done"}))
    assert asyncio.run(IW.IntakeWorkflow().run({"item": {}, "handoff_mode": "child"}))["state"] == "handed_off"

    # IntakePollWorkflow & ReportWorkflow
    async def act_poll(fn, *args, **kw):
        if fn is IA.intake_poll:
            return {"items": [{"id": "i1", "idempotency_key": "abcdefghijkl"}], "cursor": "c1", "truncated": False}
        if fn is IA.report_build:
            return {"generated_at": "2026-12-24", "wins": [1], "risks": [], "asks": []}
        if fn is IA.report_deliver:
            return [{"action": "ok"}]
        return {}

    monkeypatch.setattr(IW, "act", act_poll)
    monkeypatch.setattr(IW.workflow, "execute_child_workflow", AsyncMock(return_value={"state": "handed_off"}))
    pr = asyncio.run(IW.IntakePollWorkflow().run({"source": "kaneo"}))
    assert pr["items"][0]["state"] == "handed_off"
    rr = asyncio.run(IW.ReportWorkflow().run({"audience": "engineering_daily", "identity": {}, "sinks": ["report-json"]}))
    assert rr["wins"] == 1
