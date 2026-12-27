"""Locked Temporal time-skipping journey test for PLT-247 (UC-PLT-130 / PLT-FS-81 / PLT-F180)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import pathlib

import pytest
from temporalio.client import WorkflowFailureError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import activities as A
from orchestrator import workflows as W


def test_journey_security_program_fail_fast_missing_trivy_db_stops_on_attempt_1(tmp_path, monkeypatch):
    """Missing Trivy DB in fail_fast mode must fail non-retryably on attempt 1 (zero 4-retry storm)."""
    attempts = 0
    orig_security_scan = A.security_scan

    def _counted_scan(chief: str, repo: str, snap: dict) -> dict:
        nonlocal attempts
        attempts += 1
        return orig_security_scan(chief, repo, snap)

    monkeypatch.setenv("TRIVY_CACHE_DIR", str(tmp_path / "missing-trivy-cache"))
    monkeypatch.setenv("TRIVY_DB_POLICY", "fail_fast")
    monkeypatch.setattr(A, "_mirror", lambda repo, snap: (str(tmp_path), "HEAD"))
    monkeypatch.setattr(A.gates, "secret_scan", lambda m, b, h: {"ok": True, "violations": []})
    monkeypatch.setattr(A, "load_policy", lambda chief: {"security": {"block_severities": ["CRITICAL"], "review_severities": ["HIGH"]}})
    monkeypatch.setattr(W.workflow, "upsert_search_attributes", lambda *a, **kw: None)

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
            from temporalio import activity

            @activity.defn(name="security_scan")
            def _act_scan(chief: str, repo: str, snap: dict) -> dict:
                return _counted_scan(chief, repo, snap)

            async with Worker(
                env.client,
                task_queue="plt-247-journey",
                workflows=[W.SecurityProgram],
                activities=[_act_scan],
                activity_executor=ex,
            ):
                with pytest.raises(WorkflowFailureError):
                    await env.client.execute_workflow(
                        W.SecurityProgram.run,
                        {"chief": "PLT", "repo": "COPUR/chief-orchestrator", "snap": {"head": "abc1234", "base": "def5678"}},
                        id="plt-247-sec-fail-fast",
                        task_queue="plt-247-journey",
                    )

    asyncio.run(_run())
    assert attempts == 1, f"expected 1 non-retryable attempt, got {attempts}"
