"""Unit tests for per-module >=85% coverage gate (UC-PLT-02): batch 3 (remaining 5 modules)."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


# 1. accworker.py (push 77% -> 90%+)
def test_accworker_process_queue_alive_and_dead_kill(tmp_path, monkeypatch):
    from orchestrator import accworker, config

    monkeypatch.setattr(accworker.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout="123 CHIEF_QUEUE=chief-acceptance-99\n", stderr=""))
    assert accworker.process_queue(123) == "chief-acceptance-99"

    monkeypatch.setattr(accworker.subprocess, "run", MagicMock(side_effect=OSError("no ps")))
    assert accworker.process_queue(123) is None

    assert accworker.alive(os.getpid()) is True
    assert accworker.alive(99999999) is False

    c = config.load()
    c["paths"]["var_dir"] = str(tmp_path)
    pf = tmp_path / "dead.pid"
    pf.write_text("99999999\n")
    assert accworker.kill_tracked(pf, c) is None


# 2. chiefs/volume.py (push 75% -> 90%+)
def test_chiefs_volume_fast_end_to_end(tmp_path, monkeypatch):
    from orchestrator.chiefs import volume as V
    from orchestrator import config as C

    ds_dir = tmp_path / "ds"
    meta = V.generate_dataset(ds_dir, records=25, seed=7, now=1_700_000_000.0)
    assert meta["records"] == 25
    with pytest.raises(ValueError):
        V.generate_dataset(ds_dir, records=0)

    base = {"p95_ms": 100.0, "error_rate": 0.0, "reads_per_op": 1.0, "audits_per_write": 1.0}
    assert V.compare_baseline({"p95_ms": 80.0, "error_rate": 0.0, "reads_per_op": 1.0, "audits_per_write": 1.0}, base)["should_ratchet"] is True
    assert V.compare_baseline({"p95_ms": 120.0, "error_rate": 0.0, "reads_per_op": 1.0, "audits_per_write": 1.0}, base)["ok"] is False

    cfg = C.load()
    res = V.run_volume_suite(
        cfg,
        records=25,
        seed=7,
        iterations=2,
        page_limit=10,
        fault_delay_ms=0,
        min_free_disk_gb=0.0,
        tmp_parent=tmp_path,
    )
    assert res["records"] == 25

    # CLI main() covering lines 277-317
    bfile = tmp_path / "vol-baseline.json"
    rc = V.main([
        "--records", "25",
        "--iterations", "2",
        "--page-limit", "10",
        "--min-free-disk-gb", "0",
        "--baseline", str(bfile),
        "--ratchet",
    ])
    assert rc == 0
    assert bfile.exists()

    # Low free disk fails closed
    monkeypatch.setattr(V.shutil, "disk_usage", lambda _: SimpleNamespace(free=1024))
    with pytest.raises(RuntimeError):
        V.run_volume_suite(cfg, records=10, iterations=1, min_free_disk_gb=5.0, tmp_parent=tmp_path)


# 3. release.py (push 77% -> 88%+)
def test_release_parse_results_run_group_and_command_runner(tmp_path, monkeypatch):
    from orchestrator import release as R, config as C

    out = R.parse_results("lines", "# comment\nt1 pass\nt2 fail\n", ["t1", "t2", "t3"], {})
    assert out == {"t1": "PASS", "t2": "FAIL", "t3": "MISSING"}

    junit_xml = (
        '<testsuite>'
        '<testcase classname="c" name="a"/>'
        '<testcase classname="c" name="b"><failure/></testcase>'
        '<testcase classname="c" name="s"><skipped/></testcase>'
        '</testsuite>'
    )
    jout = R.parse_results("junit", junit_xml, ["c::a", "c::b", "c::s", "missing"], {})
    assert jout == {"c::a": "PASS", "c::b": "FAIL", "c::s": "SKIP", "missing": "MISSING"}

    cuc = json.dumps([{
        "uri": "f.feature",
        "elements": [
            {"type": "background", "line": 1, "steps": []},
            {"type": "scenario", "line": 5, "steps": [{"result": {"status": "passed"}}]},
            {"type": "scenario", "line": 10, "steps": [{"result": {"status": "skipped"}}]},
            {"type": "scenario", "line": 15, "steps": [{"result": {"status": "failed"}}]},
        ],
    }])
    cout = R.parse_results("cucumber-json", cuc, ["i1", "i2", "i3"], {"i1": "f.feature:5", "i2": "f.feature:10", "i3": "f.feature:15"})
    assert cout == {"i1": "PASS", "i2": "SKIP", "i3": "FAIL"}

    with pytest.raises(R.ReleaseError):
        R.parse_results("unknown", "", ["i1"], {})
    with pytest.raises(R.ReleaseError):
        R.parse_results("junit", "<broken", ["i1"], {})

    rc, txt = R._run_group(["python3", "-c", "print('hi')"], tmp_path, {}, 5, lambda: None)
    assert rc == 0 and "hi" in txt
    with pytest.raises(R.ReleaseError):
        R._run_group(["python3", "-c", "import time; time.sleep(5)"], tmp_path, {}, 0.1, lambda: None)

    # _command_runner (lines 98-124)
    c = C.load()
    c["limiter"]["lock_dir"] = str(tmp_path / "locks")
    rcfg = {
        "slug": "den",
        "mirror": str(tmp_path / "mirror"),
        "results_format": "lines",
        "test_command": ["echo", "{results}"],
        "test_timeout_s": 10,
        "test_cwd": ".",
    }
    @contextlib.contextmanager
    def fake_slot(*a, **kw):
        yield 0
    monkeypatch.setattr(R.L, "slot", fake_slot)
    monkeypatch.setattr(R, "_git", lambda *a, **kw: "")
    def fake_run_group(cmd, cwd, env, timeout, touch):
        pathlib.Path(cmd[1]).write_text("t1 PASS\n")
        return 0, "ok"
    monkeypatch.setattr(R, "_run_group", fake_run_group)
    monkeypatch.setattr(R.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout="", stderr=""))
    res = R._command_runner(c, rcfg, {"source_sha": "abc"}, ["t1"])
    assert res == {"t1": "PASS"}

    with pytest.raises(R.ReleaseError):
        R._command_runner(c, {**rcfg, "test_command": []}, {"source_sha": "abc"}, ["t1"])


# 4. intake/activities.py (push 71% -> 88%+)
def test_intake_activities_card_starter_and_branches(tmp_path):
    from orchestrator.intake import activities as IA
    from orchestrator.intake.core import context
    from orchestrator import config
    from temporalio.exceptions import WorkflowAlreadyStartedError, ApplicationError

    cl = MagicMock()
    cl.start_workflow = AsyncMock(return_value=None)
    cs = IA.CardStarter(AsyncMock(return_value=cl))
    assert cs("card-DEN-1", "chief-den", {"card_key": "DEN-1"}) == "started"

    wf_h = MagicMock()
    wf_h.signal = AsyncMock(return_value=None)
    cl.start_workflow = AsyncMock(side_effect=WorkflowAlreadyStartedError("id", "t"))
    cl.get_workflow_handle = MagicMock(return_value=wf_h)
    assert cs("card-DEN-1", "chief-den", {"card_key": "DEN-1"}) == "signalled_existing"

    c = config.load()
    c["intake"]["store_dir"] = str(tmp_path / "intake")
    c["intake"]["families"] = {"DEN": {"chief": "DEN", "repo": "den", "queue": "chief-den"}}
    fake_source = MagicMock()
    fake_source.poll.return_value = SimpleNamespace(items=[], cursor="cur-2")
    IA.configure(ctx=context(c), adapters={"sources": {"kaneo": fake_source}, "sinks": {}}, card_starter=lambda wid, q, inp: "started")

    item = {
        "source": "chat",
        "source_id": "s-1",
        "title": "Test item",
        "description": "Desc",
        "family": "DEN",
        "acceptance": "Feature: F\n  Scenario: S\n    Given a\n    When b\n    Then c\n",
        "kpis": ["latency < 100ms"],
    }
    norm = IA.intake_normalize(item)
    assert norm["source"] == "chat"

    with pytest.raises(ApplicationError):
        IA.intake_normalize("not-a-dict")

    d1 = IA.intake_dedupe(norm, {"user": "u1"})
    assert d1["outcome"] in ("created", "accepted")
    d2 = IA.intake_dedupe(norm, {"user": "u1"})
    assert d2["outcome"] == "duplicate"

    v = IA.intake_validate(norm)
    assert "status" in v
    rs = IA.intake_record_status(norm["id"], "ready", [])
    assert rs["status"] == "ready"

    pr = IA.intake_poll("kaneo")
    assert pr["cursor"] == "cur-2"
    cr = IA.intake_commit_cursor("kaneo", "cur-2")
    assert cr["source"] == "kaneo"
    assert IA.kaneo_client(c) is not None


# 5. workflows.py (push 83% -> 90%+)
def test_workflows_all_programs_and_paths(monkeypatch):
    from orchestrator import workflows as W, activities as A

    monkeypatch.setattr(W.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    monkeypatch.setattr(W.workflow, "patched", lambda name: True)
    monkeypatch.setattr(W.workflow, "info", lambda: SimpleNamespace(workflow_id="wf-1", is_continue_as_new_suggested=lambda: True))
    monkeypatch.setattr(W.workflow, "uuid4", lambda: SimpleNamespace(hex="abcdef123456"))

    state = {"merge_action": "would_merge", "mac_ok": True}

    async def fake_act(fn, *args, **kw):
        if fn is A.tdd_gate:
            return {"ok": True, "violations": [], "metrics": {"kpi_status": "met", "coverage_lines": 92.0, "kpis": []}}
        if fn is A.security_scan:
            return {"ok": True, "violations": [], "metrics": {"cve": {"new_count": 0}}}
        if fn is A.zerosec_scan:
            return {"ok": True, "violations": [], "metrics": {"sbom": {"new_high_critical": 0}}}
        if fn is A.policy_gate:
            return {"ok": True, "violations": []}
        if fn is A.kaneo_card:
            return {"id": "t1", "key": "DEN-1", "title": "T", "status": "to-do", "description": ""}
        if fn is A.render_spec:
            return {"dir": "/tmp/s", "files": [], "kpis": []}
        if fn is A.dispatch:
            return {"orders": "/tmp/o", "action": "would_send", "gui_lock": "acquired+released"}
        if fn is A.pr_snapshot:
            return {"head": "abc", "state": "OPEN", "gh_identity": "pat", "merge_state": "CLEAN", "checks_source": "pat"}
        if fn is A.evaluate_ci:
            return {"ok": True, "total": 1, "failing": []}
        if fn is A.evaluate_approvals:
            return {"ok": True, "approved_roles": ["security"]}
        if fn is A.merge_decision:
            return {"action": state["merge_action"], "blocking": ["ci"] if state["merge_action"] != "would_merge" else []}
        if fn is A.merge_execute:
            return {"action": "merged", "blocking": []}
        if fn is A.kaneo_done or fn is A.kaneo_done_live:
            return {"action": "done", "card": "DEN-1"}
        if fn is A.mac_guard:
            return {"ok": state["mac_ok"]}
        if fn is A.list_open_prs:
            return {"prs": [{"number": 1, "card": "DEN-1", "title": "PR1"}], "gh_identity": "pat", "report_only": []}
        if fn is A.record_sweep:
            return {"ok": True}
        if fn is A.chief_select:
            return {"chief_id": "den-1"}
        if fn is A.dispatch_live:
            return {"action": "dispatched", "kaneo": {}}
        return {"ok": True}

    monkeypatch.setattr(W, "act", fake_act)
    a = {"chief": "DEN", "repo": "r", "snap": {}, "intention": "den-mvp2"}
    assert asyncio.run(W.TddGateProgram().run(a))["ok"] is True
    assert asyncio.run(W.SecurityProgram().run(a))["ok"] is True
    assert asyncio.run(W.PolicyProgram().run(a))["ok"] is True

    async def fake_child(fn, arg, **kw):
        if fn is W.TddGateProgram.run:
            return {"ok": True, "violations": [], "metrics": {"kpi_status": "met", "coverage_lines": 92.0, "kpis": []}}
        if fn is W.SecurityProgram.run:
            return {"ok": True, "violations": [], "metrics": {"cve": {"new_count": 0}, "zerosec": {}}}
        if fn is W.PolicyProgram.run:
            return {"ok": True, "violations": []}
        return {"pr": 1, "decision": "would_merge", "blocking": []}

    monkeypatch.setattr(W.workflow, "execute_child_workflow", fake_child)

    cw = W.CardWorkflow()
    cw.progress({"pct": 50})
    cw.card_changed({"status": "in-progress"})
    cw.human_approval(("a" + "li"))
    assert asyncio.run(cw.chief_report({"pr": 1}))["accepted"] is True
    with pytest.raises(ValueError):
        cw._validate_report({})
    res = asyncio.run(cw.run({"chief": "DEN", "repo": "r", "card_key": "DEN-1", "pr": 1, "mode": "replay"}))
    assert res["state"] == "done_dry_run"
    assert cw.status()["state"] == "done_dry_run"

    # CardWorkflow blocked merge path
    state["merge_action"] = "blocked"
    res_blk = asyncio.run(W.CardWorkflow().run({"chief": "DEN", "repo": "r", "card_key": "DEN-1", "pr": 1}))
    assert res_blk["state"] == "blocked"
    state["merge_action"] = "would_merge"

    # CardWorkflow durability mode (lines 207-213)
    cw_dur = W.CardWorkflow()
    cw_dur.report = {"pr": 1}
    res_dur = asyncio.run(cw_dur.run({"chief": "DEN", "repo": "r", "card_key": "DEN-1", "mode": "durability"}))
    assert res_dur["state"] == "done_dry_run"

    # CardWorkflow live path
    cw_live = W.CardWorkflow()
    cw_live.report = {"pr": 1}
    res_live = asyncio.run(cw_live.run({"chief": "DEN", "repo": "r", "card_key": "DEN-1", "live": True}))
    assert res_live["state"] == "done"

    # PrGateWorkflow normal + report_only
    pr1 = asyncio.run(W.PrGateWorkflow().run({"chief": "DEN", "repo": "r", "pr": 1, "card": "DEN-1"}))
    assert pr1["decision"] == "would_merge"
    pr2 = asyncio.run(W.PrGateWorkflow().run({"chief": "DEN", "repo": "r", "pr": 1, "report_only": True}))
    assert pr2["decision"] == "report_only"

    # SweepWorkflow ok + deferred
    sw = asyncio.run(W.SweepWorkflow().run({"chief": "DEN", "repo": "r"}))
    assert sw["state"] == "done_dry_run"
    state["mac_ok"] = False
    sw_def = asyncio.run(W.SweepWorkflow().run({"chief": "DEN", "repo": "r"}))
    assert sw_def["state"] == "deferred"

    # CardWorkflow wait_for_report timeout -> nudge -> escalate -> blocked
    cw_stall = W.CardWorkflow()
    monkeypatch.setattr(W.workflow, "wait_condition", AsyncMock(side_effect=asyncio.TimeoutError()))
    assert asyncio.run(cw_stall._wait_for_report({"chief": "DEN", "card_key": "DEN-1", "stall_seconds": 1, "max_nudges": 1})) is False
    assert cw_stall.state == "blocked"
    cw_stall.abort("stop")
    assert cw_stall.aborted is True

    # ChiefWorkflow.run continue_as_new
    ch = W.ChiefWorkflow()
    ch.enqueue({"card_key": "DEN-1"})
    monkeypatch.setattr(W.workflow, "wait_condition", AsyncMock(return_value=None))
    monkeypatch.setattr(W.workflow, "continue_as_new", MagicMock(return_value=None))
    asyncio.run(ch.run({"chief": "DEN", "wip": 2, "queue": []}))
    W.workflow.continue_as_new.assert_called_once()
