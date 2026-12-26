"""Locked journey tests for PLT-218 (UC-PLT-102 / PLT-FS-53 / PLT-F147).

Committed first (RED on unmodified main ec3881a), chmod 444, never edited, skipped, or weakened.
"""

from __future__ import annotations

import asyncio
import importlib
from pathlib import Path
from typing import Any

import pytest
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker


def _load_sb() -> Any:
    try:
        return importlib.import_module("orchestrator.session_sandbox")
    except ModuleNotFoundError as exc:
        pytest.fail(f"Expected orchestrator.session_sandbox module: {exc}")


def test_isolated_sandbox_reaches_allowlisted_endpoint_and_destroys_scratch(tmp_path: Path) -> None:
    sb = _load_sb()
    policy = sb.SandboxPolicy(
        allowlisted_endpoints=("model-provider-adapter", "internal-orchestrator"),
        owner_boundary_confirmed=True,
        limits=sb.ResourceLimits(cpu_cores=2.0, memory_mb=512, max_pids=64, scratch_mb=256, wall_clock_s=300),
    )
    scratch_root = tmp_path / "sandboxes"
    with sb.SessionSandbox(run_id="run-310", card_key="PLT-310", policy=policy, scratch_root=scratch_root) as box:
        scratch_dir = box.scratch_dir
        assert scratch_dir.is_dir()
        resp = box.request_egress("model-provider-adapter", category="model_provider")
        assert resp["allowed"] is True
        assert box.audit_metadata()["code_context_sent_to_provider"] is True
        assert box.audit_metadata()["owner_boundary_confirmed"] is True

    assert not scratch_dir.exists(), "scratch state must be destroyed on sandbox exit"


def test_unapproved_egress_denied_by_default_and_masked_audit_recorded(tmp_path: Path) -> None:
    sb = _load_sb()
    audit_events: list[dict[str, Any]] = []
    policy = sb.SandboxPolicy(
        allowlisted_endpoints=("model-provider-adapter",),
        owner_boundary_confirmed=True,
    )
    with sb.SessionSandbox(
        run_id="run-311",
        card_key="PLT-311",
        policy=policy,
        scratch_root=tmp_path / "sandboxes",
        audit_sink=lambda ev: audit_events.append(ev),
    ) as box:
        resp = box.request_egress("unlisted-external-host", category="external_http", payload_secret="ghp_secret1234567890")
        assert resp["allowed"] is False

    assert len(audit_events) == 1
    ev = audit_events[0]
    assert ev["event"] == "egress_denied"
    assert ev["run_id"] == "run-311"
    assert ev["card_key"] == "PLT-311"
    assert ev["destination_category"] == "external_http"
    assert "ghp_secret1234567890" not in str(ev)


def test_resource_limit_breach_terminates_cleanly_without_affecting_sibling(tmp_path: Path) -> None:
    sb = _load_sb()
    policy = sb.SandboxPolicy(
        allowlisted_endpoints=("model-provider-adapter",),
        owner_boundary_confirmed=True,
        limits=sb.ResourceLimits(cpu_cores=1.0, memory_mb=256, max_pids=32, scratch_mb=128, wall_clock_s=60),
    )
    with (
        sb.SessionSandbox(run_id="run-312", card_key="PLT-312", policy=policy, scratch_root=tmp_path / "sb") as box_a,
        sb.SessionSandbox(run_id="run-sibling", card_key="PLT-399", policy=policy, scratch_root=tmp_path / "sb") as box_b,
    ):
        breach = box_a.enforce_usage(memory_mb=512, pids=10)
        assert breach["terminated"] is True
        assert "memory" in breach["reason"]
        assert box_a.terminated is True
        assert box_b.terminated is False
        assert box_b.request_egress("model-provider-adapter", category="model_provider")["allowed"] is True


def test_unconfirmed_model_provider_boundary_fails_closed(tmp_path: Path) -> None:
    sb = _load_sb()
    policy = sb.SandboxPolicy(
        allowlisted_endpoints=("model-provider-adapter",),
        owner_boundary_confirmed=False,
    )
    with pytest.raises(sb.BoundaryConfirmationError):
        sb.SessionSandbox(run_id="run-313", card_key="PLT-313", policy=policy, scratch_root=tmp_path / "sb").start()


def test_sandboxed_session_workflow_patched_runs_in_time_skipping_env() -> None:
    sb = _load_sb()

    @activity.defn(name="run_sandboxed_session_activity")
    async def stub_run(inp: dict[str, Any]) -> dict[str, Any]:
        return {"status": "completed", "card_key": inp["card_key"], "egress_denied": 0}

    async def _run() -> dict[str, Any]:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="plt-218-test",
                workflows=[sb.SandboxedSessionWorkflow],
                activities=[stub_run],
            ):
                return await env.client.execute_workflow(
                    sb.SandboxedSessionWorkflow.run,
                    {"card_key": "PLT-310", "run_id": "run-310"},
                    id="plt-sandbox-test-310",
                    task_queue="plt-218-test",
                )

    out = asyncio.run(_run())
    assert out["status"] == "completed"
    assert out["card_key"] == "PLT-310"
