"""Journey: the Temporal DebtReconcileWorkflow runs the debt lifecycle reconciliation activity."""
from __future__ import annotations

import asyncio
import concurrent.futures
import uuid

from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker


def test_debt_reconcile_workflow_applies_lifecycle_and_is_idempotent(tmp_path):
    from orchestrator import debt_escalation as DE
    from orchestrator import debt_reconcile as DR

    store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    repo = "COPUR/example-framework"
    merged = store.record_debt(family="MSF", repo=repo, card_key="", gate="gate_b",
                               finding="gate_b:coverage_below_85", severity="major", src_ref=f"{repo}#1")
    closed = store.record_debt(family="MSF", repo=repo, card_key="", gate="gate_b",
                               finding="gate_b:ci_failed", severity="major", src_ref=f"{repo}#2")
    live_a = store.record_debt(family="MSF", repo=repo, card_key="", gate="gate_b",
                               finding="gate_b:manifest_broken", severity="major", src_ref=f"{repo}#3")
    live_b = store.record_debt(family="MSF", repo=repo, card_key="", gate="gate_b",
                               finding="gate_b:manifest_broken", severity="major", src_ref=f"{repo}#4")
    states = {
        (repo, 1): {"state": "merged", "landed": True},
        (repo, 2): {"state": "closed"},
        (repo, 3): {"state": "open"},
        (repo, 4): {"state": "open"},
    }
    DR.set_debt_reconcile_hooks(
        debt_store=store,
        pr_info=lambda r, n: states.get((r, n)),
        gate_b_history=[],
        gate_a_approvals={},
        audit_path=tmp_path / "audit.jsonl",
    )
    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            tq = f"debt-reconcile-{uuid.uuid4().hex[:8]}"
            async with Worker(
                env.client,
                task_queue=tq,
                workflows=[DR.DebtReconcileWorkflow],
                activities=[DR.debt_reconcile_activity],
                activity_executor=concurrent.futures.ThreadPoolExecutor(max_workers=2),
            ):
                first = await env.client.execute_workflow(
                    DR.DebtReconcileWorkflow.run, {"apply": True, "families": ["MSF"]},
                    id=f"debt-reconcile-{uuid.uuid4().hex[:8]}", task_queue=tq,
                )
                second = await env.client.execute_workflow(
                    DR.DebtReconcileWorkflow.run, {"apply": True, "families": ["MSF"]},
                    id=f"debt-reconcile-{uuid.uuid4().hex[:8]}", task_queue=tq,
                )
        return first, second

    try:
        first, second = asyncio.run(_run())
    finally:
        DR.clear_debt_reconcile_hooks()
    assert first["resolved"]["source_pr_merged"] == 1
    assert first["resolved"]["source_pr_closed"] == 1
    assert first["resolved"]["duplicate"] == 1
    open_ids = {d["debt_id"] for d in store.open_debt_for(family="MSF")}
    assert merged["debt_id"] not in open_ids and closed["debt_id"] not in open_ids
    assert len(open_ids & {live_a["debt_id"], live_b["debt_id"]}) == 1
    assert sum(second["resolved"].values()) == 0
    sel = DE.select_debt_for_dispatch(store.open_debt_for(family="MSF"), limit=3)
    assert len(sel["attached"]) == 1
