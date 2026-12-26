"""Locked journey tests for PLT-212 (UC-PLT-96 / PLT-FS-47 / PLT-F141).

Committed first (RED on unmodified main ec3881a), chmod 444, never edited, skipped, or weakened.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_wv() -> Any:
    try:
        return importlib.import_module("orchestrator.workflow_versioning")
    except ModuleNotFoundError as exc:
        pytest.fail(f"Expected orchestrator.workflow_versioning module: {exc}")


def test_inventory_catalogs_every_registered_workflow_and_patch_marker() -> None:
    wv = _load_wv()
    inv_path = REPO_ROOT / "policy" / "workflow-versioning-inventory.json"
    assert inv_path.is_file(), "missing machine-readable workflow inventory"

    report = wv.verify_repository_inventory(REPO_ROOT / "src" / "orchestrator", inv_path)
    assert report["ok"] is True, report
    names = {w["name"] for w in report["workflows"]}
    assert {"ChiefWorkflow", "CardWorkflow", "SweepWorkflow"} <= names
    card_wf = next(w for w in report["workflows"] if w["name"] == "CardWorkflow")
    assert "live-dispatch-v1" in card_wf["active_patches"]
    assert "release-replay-v1" in card_wf["active_patches"]
    assert "human-approval-optional-v1" in card_wf["active_patches"]


def test_altering_workflow_activity_sequence_without_marker_fails_ci() -> None:
    wv = _load_wv()
    base_src = '''
from temporalio import workflow

@workflow.defn
class SampleWorkflow:
    @workflow.run
    async def run(self, a: dict) -> None:
        await workflow.execute_activity("validate-card", a)
        await workflow.execute_activity("dispatch-chief", a)
'''
    head_src = '''
from temporalio import workflow

@workflow.defn
class SampleWorkflow:
    @workflow.run
    async def run(self, a: dict) -> None:
        await workflow.execute_activity("validate-card", a)
        await workflow.sleep(10)
        await workflow.execute_activity("dispatch-chief", a)
'''
    res = wv.check_workflow_diff(base_src, head_src, inventory_patches={})
    assert res["ok"] is False
    assert any("SampleWorkflow" in v for v in res["violations"])


def test_guarding_workflow_change_with_patched_and_inventory_passes() -> None:
    wv = _load_wv()
    base_src = '''
from temporalio import workflow

@workflow.defn
class SampleWorkflow:
    @workflow.run
    async def run(self, a: dict) -> None:
        await workflow.execute_activity("validate-card", a)
        await workflow.execute_activity("dispatch-chief", a)
'''
    head_src = '''
from temporalio import workflow

@workflow.defn
class SampleWorkflow:
    @workflow.run
    async def run(self, a: dict) -> None:
        await workflow.execute_activity("validate-card", a)
        if workflow.patched("cancel-queued-card-v1"):
            await workflow.sleep(10)
        await workflow.execute_activity("dispatch-chief", a)
'''
    res = wv.check_workflow_diff(
        base_src,
        head_src,
        inventory_patches={"SampleWorkflow": ["cancel-queued-card-v1"]},
    )
    assert res["ok"] is True, res
    assert res["violations"] == []


def test_pure_non_command_edit_passes_without_fake_patch_id() -> None:
    wv = _load_wv()
    base_src = '''
from temporalio import workflow

@workflow.defn
class SampleWorkflow:
    @workflow.run
    async def run(self, a: dict) -> None:
        await workflow.execute_activity("validate-card", a)
'''
    head_src = '''
from temporalio import workflow

@workflow.defn
class SampleWorkflow:
    """Updated docstring only."""
    @workflow.run
    async def run(self, a: dict[str, object]) -> None:
        # Pure comment edit
        await workflow.execute_activity("validate-card", a)
'''
    res = wv.check_workflow_diff(base_src, head_src, inventory_patches={})
    assert res["ok"] is True, res


def test_retiring_patch_branch_while_open_runs_exist_is_blocked() -> None:
    wv = _load_wv()
    blocked = wv.evaluate_patch_retirement(
        patch_id="legacy-outcome-v1",
        stage="deprecate",
        namespace="fam-plt",
        open_execution_count_fn=lambda _ns, _pid: 1,
    )
    assert blocked["ok"] is False
    assert "open" in blocked["reason"].lower()

    allowed = wv.evaluate_patch_retirement(
        patch_id="legacy-outcome-v1",
        stage="deprecate",
        namespace="fam-plt",
        open_execution_count_fn=lambda _ns, _pid: 0,
    )
    assert allowed["ok"] is True
