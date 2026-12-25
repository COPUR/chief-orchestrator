"""TDD unit tests for PLT-161 / UC-PLT-03: intake-poll-kaneo schedule & DEN intake coexistence with chief-plt bridge."""
from __future__ import annotations

import asyncio
import os
import pathlib
import subprocess
import sys

import pytest
from temporalio.exceptions import ApplicationError

from orchestrator import config as C
from orchestrator.intake import activities as IA, workflows as IW
from orchestrator.intake.core import context

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_intake_poll_disabled_known_source_returns_skipped_no_error(tmp_path):
    c = C.load(path=ROOT / "config/orchestrator.yaml", env={})
    c["intake"]["store_dir"] = str(tmp_path / "intake")
    c["intake"]["sources"]["kaneo"]["enabled"] = False
    IA.configure(ctx=context(c), adapters={"sources": {}, "sinks": {}})

    res = IA.intake_poll("kaneo")
    assert res["skipped"] is True
    assert res["items"] == []
    assert res["truncated"] is False


def test_intake_poll_unknown_source_still_fails_closed(tmp_path):
    c = C.load(path=ROOT / "config/orchestrator.yaml", env={})
    c["intake"]["store_dir"] = str(tmp_path / "intake")
    IA.configure(ctx=context(c), adapters={"sources": {}, "sinks": {}})

    with pytest.raises(ApplicationError):
        IA.intake_poll("totally-unknown-source")


def test_intake_poll_workflow_skips_commit_when_source_disabled(monkeypatch):
    monkeypatch.setattr(IW.workflow, "upsert_search_attributes", lambda *a, **kw: None)
    called = []

    async def fake_act(fn, *args, **kw):
        called.append(fn)
        if fn is IA.intake_poll:
            return {"items": [], "cursor": None, "truncated": False, "skipped": True, "reason": "source 'kaneo' disabled"}
        return {}

    monkeypatch.setattr(IW, "act", fake_act)
    res = asyncio.run(IW.IntakePollWorkflow().run({"source": "kaneo"}))
    assert res["skipped"] is True
    assert res["items"] == []
    assert IA.intake_commit_cursor not in called


def test_setup_chief_workers_den_intake_coexists_with_chief_plt_bridge(tmp_path):
    script = ROOT / "deploy" / "vm" / "setup-chief-workers.sh"

    # Without ENABLE_DEN_INTAKE: kaneo source disabled, chief-plt bridge active
    out_off = tmp_path / "vm-off.yaml"
    r1 = subprocess.run(
        ["bash", str(script), "generate-config", str(ROOT / "config/orchestrator.yaml"), str(out_off), sys.executable],
        capture_output=True, text=True, timeout=30,
    )
    assert r1.returncode == 0, r1.stderr
    cfg_off = C.load(path=out_off, env={"CHIEF_QUEUE": "chief-plt", "CHIEF_PROFILE": "live"})
    assert cfg_off["intake"]["colocate_on"] == "chief-plt"
    assert cfg_off["intake"]["handoff"]["mode"] == "chief_enqueue"
    assert cfg_off["intake"]["sources"]["kaneo"]["enabled"] is False

    # With ENABLE_DEN_INTAKE=1: DEN kaneo source enabled AND chief-plt bridge still active
    out_on = tmp_path / "vm-on.yaml"
    env_on = {**os.environ, "ENABLE_DEN_INTAKE": "1"}
    r2 = subprocess.run(
        ["bash", str(script), "generate-config", str(ROOT / "config/orchestrator.yaml"), str(out_on), sys.executable],
        capture_output=True, text=True, timeout=30, env=env_on,
    )
    assert r2.returncode == 0, r2.stderr
    cfg_on = C.load(path=out_on, env={"CHIEF_QUEUE": "chief-plt", "CHIEF_PROFILE": "live"})
    assert cfg_on["intake"]["colocate_on"] == "chief-plt"
    assert cfg_on["intake"]["handoff"]["mode"] == "chief_enqueue"
    assert cfg_on["intake"]["sources"]["kaneo"]["enabled"] is True
