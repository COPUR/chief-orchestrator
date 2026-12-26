"""Locked round-2 wiring proof journey test for PLT-225 (UC-PLT-110 / PLT-FS-61 / PLT-F160).

Committed failing first (RED) before production worker wiring; never edited, skipped, or weakened.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
from pathlib import Path
from typing import Any

from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import namespace_registry as nr
from orchestrator import worker as W


def test_production_worker_wiring_and_operator_command_persist_nexus_verdict(tmp_path: Path) -> None:
    """Real worker registration (WORKFLOWS + ACTS) + operator command run end-to-end and persist Nexus verdict."""
    assert nr.NamespaceRegistryCheckWorkflow in W.WORKFLOWS, (
        "NamespaceRegistryCheckWorkflow must be registered in orchestrator.worker.WORKFLOWS"
    )
    registered_act_names = {getattr(fn, "__name__", "") for fn in W.ACTS}
    for req_act in (
        "search_attribute_scan_activity",
        "search_attribute_reconcile_activity",
        "nexus_probe_activity",
    ):
        assert req_act in registered_act_names, f"{req_act} must be registered in orchestrator.worker.ACTS"

    state_file = tmp_path / "namespace-registry-state.json"
    ns_state_file = tmp_path / "fam-den-state.json"
    ns_state_file.write_text(
        json.dumps(
            {
                "exists": True,
                "retention_days": 30,
                "executions": 0,
                "keyword_attrs": [
                    "Chief", "CardKey", "CardState", "Mvp",
                    "KpiStatus", "SecurityStatus",
                    "UseCaseId", "FeatureSetId", "FeatureId", "Program",
                ],
                "mutations": [],
            }
        ),
        encoding="utf-8",
    )

    async def _run() -> dict[str, Any]:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                worker = Worker(
                    env.client,
                    task_queue="chief-plt",
                    workflows=W.WORKFLOWS,
                    activities=W.ACTS,
                    activity_executor=ex,
                )
                async with worker:
                    return await nr.run_namespace_registry_check_command(
                        env.client,
                        namespace="fam-den",
                        task_queue="chief-plt",
                        src_dir=str(Path(__file__).resolve().parents[2] / "src" / "orchestrator"),
                        ns_state_path=str(ns_state_file),
                        verdict_state_path=str(state_file),
                    )

    out = asyncio.run(_run())
    assert out["ok"] is True
    assert out["namespace"] == "fam-den"
    assert len(out["freed"]) == 4
    assert set(out["registered"]) == {"productGroup", "product", "featureset", "feature"}
    assert out["nexus_verdict"] in ("nexus-verified", "fallback-start-and-signal")

    persisted = nr.read_nexus_verdict(state_file)
    assert persisted["verdict"] == out["nexus_verdict"]
    assert persisted["source"] == "orch"
    assert persisted["target"] == "fam-den"
