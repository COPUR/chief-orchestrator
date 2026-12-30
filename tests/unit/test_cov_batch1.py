"""Unit tests for per-module >=85% coverage gate (UC-PLT-02): batch 1 (8 small modules)."""
from __future__ import annotations

import asyncio
import io
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


# 1. canary.py & canary_worker.py
def test_canary_cli_probes_and_worker(monkeypatch):
    from orchestrator import canary, canary_worker

    monkeypatch.setattr(canary.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout="ok", stderr=""))
    assert canary.set_current("v2") == "ok"
    assert canary.set_ramp("v2", 25) == "ok"
    assert canary.set_ramp("v2", None) == "ok"

    monkeypatch.setattr(canary.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, stdout="", stderr="boom"))
    with pytest.raises(RuntimeError):
        canary.set_current("v2")

    class FakeHandle:
        def __init__(self, res):
            self._res = res
        async def result(self):
            return self._res

    class FakeClient:
        def __init__(self):
            self.n = 0
        async def start_workflow(self, *a, **kw):
            self.n += 1
            return FakeHandle({"build": "v1" if self.n == 1 else "v2", "kpi_met": True})

    stats = asyncio.run(canary.run_probes(FakeClient(), 2, "t1"))
    assert stats["by_build"] == {"v1": 1, "v2": 1}
    assert stats["kpi_met"] == {"v1": 1.0, "v2": 1.0}

    # CanaryProbeWorkflow.run & whoami
    assert "build" in canary.whoami()
    monkeypatch.setattr(canary.workflow, "execute_activity", AsyncMock(return_value={"build": "v1", "kpi_met": True}))
    assert asyncio.run(canary.CanaryProbeWorkflow().run()) == {"build": "v1", "kpi_met": True}

    # canary_worker.main
    fake_worker_inst = MagicMock()
    fake_worker_inst.run = AsyncMock(return_value=None)
    monkeypatch.setattr(canary_worker, "connect", AsyncMock(return_value=object()))
    monkeypatch.setattr(canary_worker, "Worker", MagicMock(return_value=fake_worker_inst))
    asyncio.run(canary_worker.main())
    fake_worker_inst.run.assert_awaited_once()


# 2. cli.py
def test_cli_list_and_result(monkeypatch, capsys):
    from orchestrator import cli

    class FakeWF:
        id = "wf-1"
        status = SimpleNamespace(name="COMPLETED")
        search_attributes = {"Chief": "DEN"}

    class FakeClient:
        async def list_workflows(self, q):
            yield FakeWF()
        def get_workflow_handle(self, wid):
            h = MagicMock()
            h.result = AsyncMock(return_value={"ok": True, "wid": wid})
            return h

    monkeypatch.setattr(cli, "connect", AsyncMock(return_value=FakeClient()))
    asyncio.run(cli.main(["list"]))
    out = capsys.readouterr().out
    assert "wf-1" in out and "COMPLETED" in out

    asyncio.run(cli.main(["result", "wf-1"]))
    out2 = capsys.readouterr().out
    assert '"ok": true' in out2


# 3. bootstrap.py
def test_bootstrap_main(monkeypatch, capsys):
    from orchestrator import bootstrap
    from temporalio.client import ScheduleAlreadyRunningError

    c = MagicMock()
    c.create_schedule = AsyncMock(return_value=None)
    c.start_workflow = AsyncMock(return_value=None)
    monkeypatch.setattr(bootstrap, "connect", AsyncMock(return_value=c))
    asyncio.run(bootstrap.main())
    out = capsys.readouterr().out
    assert "created (paused)" in out
    assert "ChiefWorkflow chief-DEN started" in out

    # Already exists + start_chief=False + start_workflow error
    c.create_schedule = AsyncMock(side_effect=ScheduleAlreadyRunningError())
    asyncio.run(bootstrap.main(start_chief=False))
    assert "exists:" in capsys.readouterr().out

    c.start_workflow = AsyncMock(side_effect=RuntimeError("already running"))
    asyncio.run(bootstrap.main(start_chief=True))
    assert "RuntimeError" in capsys.readouterr().out


# 4. worker.py
def test_worker_build_and_main(monkeypatch):
    from orchestrator import worker, config
    from orchestrator.intake import worker as iworker

    fake_w = MagicMock()
    fake_w.run = AsyncMock(return_value=None)
    monkeypatch.setattr(worker, "Worker", MagicMock(return_value=fake_w))
    monkeypatch.setattr(iworker, "build_worker", MagicMock(return_value=(fake_w, MagicMock())))
    c = config.load()
    c["worker"]["queue"] = "chief-den"
    c["intake"]["colocate_on"] = "chief-den"
    ws = worker.build_workers(object(), c)
    assert len(ws) == 2

    monkeypatch.setattr(worker.WB, "boot", lambda: None)
    conn_mock = AsyncMock(return_value=object())
    monkeypatch.setattr(worker.WB, "connect_with_retry", conn_mock)
    monkeypatch.setattr(worker, "build_workers", MagicMock(return_value=[fake_w]))
    asyncio.run(worker.main())
    conn_mock.assert_awaited_once()
    fake_w.run.assert_awaited()


# 5. chiefs/tokens.py
def test_chiefs_tokens_mint_and_main():
    from orchestrator.chiefs import tokens

    buf = io.StringIO()
    assert tokens.main(["den-chief", "DEN", "chief.self"], out=buf) == 0
    assert "cgw_" in buf.getvalue()
    assert tokens.main(["only-one"], out=buf) == 2

    with pytest.raises(ValueError):
        tokens.mint("BAD ID!", "DEN", ["chief"])
    with pytest.raises(ValueError):
        tokens.mint("den-chief", "bad-fam", ["chief"])
    with pytest.raises(ValueError):
        tokens.mint("den-chief", "DEN", ["not-a-role"])


# 6. intake/worker.py
def test_intake_worker_build_run_main(monkeypatch):
    from orchestrator.intake import worker as iw
    from orchestrator import config

    fake_w = MagicMock()
    fake_w.run = AsyncMock(return_value=None)
    monkeypatch.setattr(iw, "Worker", MagicMock(return_value=fake_w))
    c = config.load()
    w, ex = iw.build_worker(object(), c)
    ex.shutdown(wait=False)
    assert w is fake_w

    asyncio.run(iw.run(c=c, connect=AsyncMock(return_value=object())))
    fake_w.run.assert_awaited()

    monkeypatch.setattr(iw, "run", AsyncMock(return_value=None))
    iw.main()


# 7. chiefs/hook.py
def test_chiefs_hook_error_paths(monkeypatch):
    from orchestrator.chiefs import hook, gateway as G

    buf = io.StringIO()
    monkeypatch.setattr(G, "identity_from_env", lambda c, e: None)
    assert hook.main(["--family", "DEN"], env={}, out=buf) == 3

    monkeypatch.setattr(G, "identity_from_env", lambda c, e: {"chief_id": "den", "roles": ["chief"]})

    class FakeGW:
        def __init__(self, responses):
            self._r = list(responses)
        def handle(self, req, ident):
            return self._r.pop(0)

    monkeypatch.setattr(G, "build", lambda c, env=None, signal=None: FakeGW([
        {"error": {"code": G.FORBIDDEN, "message": "denied"}},
        {"result": {"isError": False, "structuredContent": {}}},
    ]))
    assert hook.main(["--family", "DEN"], env={}, out=io.StringIO()) == 4

    monkeypatch.setattr(G, "build", lambda c, env=None, signal=None: FakeGW([
        {"result": {"isError": True, "structuredContent": {"error": "reg err"}}},
        {"result": {"isError": False, "structuredContent": {}}},
    ]))
    monkeypatch.setattr(G, "build", lambda c, env=None, signal=None: FakeGW([
        {"result": {"isError": False, "structuredContent": {"ok": True}}},
        {"result": {"isError": False, "structuredContent": {"work": {"card_key": "ORCH-82", "title": "t", "orders": "/tmp/o.md"}}}},
    ]))
    buf2 = io.StringIO()
    assert hook.main(["--family", "DEN"], env={}, out=buf2) == 0
    assert "ORCH-82" in buf2.getvalue()
