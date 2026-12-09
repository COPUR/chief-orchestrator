"""Integration: CLI, bootstrap, worker mains and the real DEN-87 replay, in-process against the real Temporal server."""
import asyncio, json, os, pathlib, sys, uuid
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import bootstrap, canary_worker, cli, worker
from orchestrator.client import connect


def test_replay_den87_in_process_real_tools(run_in_worker):
    """Same card as acceptance A1 but in-process so workflow/activity code is measured. Dry run only."""
    async def scenario(c, q):
        h = await c.start_workflow("CardWorkflow", {"chief": "DEN", "card_key": "DEN-87", "repo": "COPUR/daily-ev-news-agent", "pr": 25,
                                                     "mode": "replay", "mvp": "MVP-2", "intention": "den-mvp2"},
                                   id=f"it-den87-{uuid.uuid4().hex[:6]}", task_queue=q)
        return await h.result()
    res = run_in_worker(scenario)
    steps = {s["step"]: s for s in res["steps"]}
    assert res["state"] == "done_dry_run" and res["kpi_status"] == "met", {k: v for k, v in steps.items() if k in ("tdd_gate", "security", "policy", "merge_decision")}
    assert steps["merge_decision"]["head"].startswith("230d92ba")
    assert steps["security"]["metrics"]["zerosec"]["sbom"]["new_high_critical"] == 0
    assert steps["security"]["metrics"]["zerosec"]["foxguard"]["new_critical"] == 0


def test_cli_list_and_result(run_in_worker, capsys):
    async def scenario(c, q):
        wid = f"it-sweep-{uuid.uuid4().hex[:6]}"
        await c.execute_workflow("SweepWorkflow", {"chief": "DEN", "only": []}, id=wid, task_queue=q)  # only=[]: hermetic, no live GitHub gating
        await cli.main(["list", f'WorkflowId="{wid}"'])
        await cli.main(["result", wid])
        await cli.main(["list"])
        return wid
    wid = run_in_worker(scenario)
    out = capsys.readouterr().out
    assert wid in out and '"guard"' in out


def test_bootstrap_is_idempotent_and_never_unpauses(capsys):
    """Bootstrap never changes the paused state of an existing schedule (Phase 1: den-sweep is legitimately unpaused while
    the PAT is in the keychain, so 'paused' is compared before/after instead of being hard-coded; a fresh schedule is
    created paused, see test_bootstrap_creates_paused_and_never_unpauses_a_fresh_schedule)."""
    async def paused():
        d = await (await connect()).get_schedule_handle("den-sweep").describe()
        return d.schedule.state.paused
    before = asyncio.run(paused())
    asyncio.run(bootstrap.main())
    out = capsys.readouterr().out
    assert "den-sweep" in out and "chief-DEN" in out
    assert asyncio.run(paused()) is before


def test_bootstrap_creates_paused_and_never_unpauses_a_fresh_schedule(capsys):
    sid = f"it-bootstrap-{uuid.uuid4().hex[:6]}"

    async def go():
        c = await connect()
        try:
            await bootstrap.main(schedule_id=sid, start_chief=False)
            h = c.get_schedule_handle(sid)
            first = (await h.describe()).schedule.state.paused
            await bootstrap.main(schedule_id=sid, start_chief=False)
            second = (await h.describe()).schedule.state.paused
            return first, second
        finally:
            await c.get_schedule_handle(sid).delete()
    assert asyncio.run(go()) == (True, True)
    assert "created (paused)" in capsys.readouterr().out


def test_worker_main_polls_until_cancelled(monkeypatch):
    monkeypatch.setenv("CHIEF_QUEUE", f"it-main-{uuid.uuid4().hex[:6]}")
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(asyncio.wait_for(worker.main(), 4))


def test_canary_worker_main_polls_until_cancelled(monkeypatch):
    monkeypatch.setenv("CHIEF_BUILD_ID", "v1")
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(asyncio.wait_for(canary_worker.main(), 4))
