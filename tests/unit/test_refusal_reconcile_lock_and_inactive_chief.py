"""Refusal reconciliation waits for the shared state lock and skips families without a live chief."""
from __future__ import annotations

import asyncio
import fcntl
import json

import pytest
from temporalio.client import WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode


@pytest.fixture()
def env(tmp_path, monkeypatch):
    from orchestrator import client as client_mod
    from orchestrator import config as cfg_mod
    from orchestrator import missing_tier_recovery as M

    intake = tmp_path / "intake"
    intake.mkdir()
    state_file = tmp_path / "idem.json"
    state_file.write_text(json.dumps({}))
    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(intake))
    holds = tmp_path / "holds"
    holds.mkdir()
    monkeypatch.setenv("CHIEF_FEED_HOLD_DIR", str(holds))
    real_cfg = cfg_mod.cfg()
    monkeypatch.setattr(cfg_mod, "cfg", lambda *a, **kw: {
        **real_cfg, "vm_dispatch": {**(real_cfg.get("vm_dispatch") or {}), "state_file": str(state_file)}})
    card = intake / "card.md"
    card.write_text("ORDERS v2\nCard: PLT-2\nBand: S3\nImplement the feature.\n")
    data = {"status": WorkflowExecutionStatus.RUNNING, "error": None, "sent": [], "history": True}

    class Handle:
        async def describe(self):
            if data["error"] is not None:
                raise data["error"]
            return type("Description", (), {"status": data["status"]})()

        async def signal(self, name, payload):
            data["sent"].append((name, payload))

    class Client:
        def get_workflow_handle(self, wid):
            return Handle()

    async def connect():
        return Client()

    async def history(client, wid, fam):
        assert data["history"], "history of a non-live chief must not be read"
        own_card = intake / f"{fam}-card.md"
        own_card.write_text(f"ORDERS v2\nCard: {fam}-2\nBand: S3\nImplement the {fam} feature.\n")
        return [{"card_key": f"{fam}-2", "attempt_key": f"{fam}-2:old", "family": fam, "capability_tier": "",
                 "order_path": str(own_card)}]

    monkeypatch.setattr(client_mod, "connect", connect)
    monkeypatch.setattr(M, "_history_refusals", history)
    rdir = intake / ".reauthor"
    rdir.mkdir()
    data.update({"M": M, "rdir": rdir})
    return data


def test_family_waits_for_shared_lock_and_then_reconciles(env):
    M = env["M"]

    async def run():
        with open(env["rdir"] / ".reconcile.lock", "a", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            task = asyncio.create_task(M.reconcile_missing_tier_refusals_activity("PLT"))
            await asyncio.sleep(0.15)
            assert not task.done()
            assert env["sent"] == []
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        return await task

    result = asyncio.run(run())
    assert result["status"] == "ok"
    assert len(env["sent"]) == 1


def test_concurrent_families_both_reconcile_without_losing_state(env):
    M = env["M"]

    async def run():
        return await asyncio.gather(
            M.reconcile_missing_tier_refusals_activity("PLT"),
            M.reconcile_missing_tier_refusals_activity("DEN"),
        )

    results = asyncio.run(run())
    assert [r["status"] for r in results] == ["ok", "ok"]
    state = json.loads((env["rdir"] / "missing-tier-reconcile.json").read_text())
    assert set(state["attempts"]) == {"PLT-2:old", "DEN-2:old"}
    assert len(env["sent"]) == 2


def test_lock_timeout_is_reported_and_retried_not_silently_skipped(env, monkeypatch):
    from temporalio.exceptions import ApplicationError

    M = env["M"]
    monkeypatch.setattr(M, "_RECONCILE_LOCK_TIMEOUT_S", 0.05)
    with open(env["rdir"] / ".reconcile.lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ApplicationError, match="lock"):
            asyncio.run(M.reconcile_missing_tier_refusals_activity("PLT"))
    assert env["sent"] == []


@pytest.mark.parametrize("status", [None, WorkflowExecutionStatus.COMPLETED, WorkflowExecutionStatus.TERMINATED,
                                    WorkflowExecutionStatus.FAILED])
def test_family_without_live_chief_is_skipped_cleanly(env, status):
    M = env["M"]
    env["history"] = False
    if status is None:
        env["error"] = RPCError("workflow not found", RPCStatusCode.NOT_FOUND, b"")
    else:
        env["status"] = status
    result = asyncio.run(M.reconcile_missing_tier_refusals_activity("CBDC"))
    assert result["status"] == "skipped_no_live_chief"
    assert "error" not in result
    assert env["sent"] == []


def test_temporal_outage_is_still_reported_as_unreadable(env):
    M = env["M"]
    env["error"] = RPCError("unavailable", RPCStatusCode.UNAVAILABLE, b"")
    result = asyncio.run(M.reconcile_missing_tier_refusals_activity("PLT"))
    assert result["status"] == "history_unreadable"
    assert result["error"] == "RPCError"
