"""Locked journey tests for PLT-225 (UC-PLT-110 / PLT-FS-61 / PLT-F160).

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

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_nr() -> Any:
    try:
        return importlib.import_module("orchestrator.namespace_registry")
    except ModuleNotFoundError as exc:
        pytest.fail(f"Expected orchestrator.namespace_registry module: {exc}")


def test_registry_resolves_live_families_analysts_cbdc_and_unused() -> None:
    nr = _load_nr()
    reg = nr.load_namespace_registry()

    assert reg.resolve_role("DEN") == {"namespace": "fam-den", "queue": "chief-den", "live": True}
    assert reg.resolve_role("CON") == {"namespace": "fam-con", "queue": "chief-con", "live": True}
    assert reg.resolve_role("LEND") == {"namespace": "fam-lend", "queue": "chief-lend", "live": True}
    assert reg.resolve_role("MSF") == {"namespace": "fam-msf", "queue": "chief-msf", "live": True}
    assert reg.resolve_role("OPF") == {"namespace": "fam-opf", "queue": "chief-opf", "live": True}
    assert reg.resolve_role("CBDC") == {"namespace": "fam-cbdc", "queue": "chief-cbdc", "live": False}

    for role in ("PLT", "PLT-BA", "BDAT-BA"):
        assert reg.resolve_role(role) == {"namespace": "fam-plt", "queue": "chief-plt", "live": True}

    assert reg.orchestrator_namespace == "orch"
    for unused in ("fam-agap", "fam-fbx", "fam-xbf", "fam-x.product"):
        assert reg.is_unused(unused) is True


def test_scan_frees_four_unreferenced_slots_idempotently_keeping_card_workflow_attrs() -> None:
    nr = _load_nr()
    all_10 = [
        "Chief", "CardKey", "CardState", "Mvp",
        "KpiStatus", "SecurityStatus",
        "UseCaseId", "FeatureSetId", "FeatureId", "Program",
    ]
    used_by_fam = nr.scan_fam_search_attribute_usage(REPO_ROOT / "src" / "orchestrator")
    for required_keep in ("Mvp", "Chief", "CardKey", "CardState"):
        assert required_keep in used_by_fam

    # Mock admin client for an empty 30-day retention namespace
    state = {
        "exists": True,
        "retention_days": 30,
        "executions": 0,
        "keyword_attrs": list(all_10),
        "mutations": [],
    }

    res1 = nr.reconcile_namespace_search_attributes(
        namespace="fam-den",
        ns_state=state,
        used_attrs=used_by_fam,
    )
    assert res1["ok"] is True
    assert len(res1["freed"]) == 4
    for keep in ("Mvp", "Chief", "CardKey", "CardState"):
        assert keep in state["keyword_attrs"]
    for added in ("productGroup", "product", "featureset", "feature"):
        assert added in state["keyword_attrs"]

    mutations_after_run1 = len(state["mutations"])
    assert mutations_after_run1 > 0

    res2 = nr.reconcile_namespace_search_attributes(
        namespace="fam-den",
        ns_state=state,
        used_attrs=used_by_fam,
    )
    assert res2["ok"] is True
    assert res2["freed"] == []
    assert res2["registered"] == []
    assert len(state["mutations"]) == mutations_after_run1


def test_reclamation_fails_closed_when_fewer_than_four_slots_unreferenced() -> None:
    nr = _load_nr()
    all_10 = [
        "Chief", "CardKey", "CardState", "Mvp",
        "KpiStatus", "SecurityStatus", "Program",
        "UseCaseId", "FeatureSetId", "FeatureId",
    ]
    used_7 = {"Chief", "CardKey", "CardState", "Mvp", "KpiStatus", "SecurityStatus", "Program"}
    state = {
        "exists": True,
        "retention_days": 30,
        "executions": 0,
        "keyword_attrs": list(all_10),
        "mutations": [],
    }
    res = nr.reconcile_namespace_search_attributes(
        namespace="fam-den",
        ns_state=state,
        used_attrs=used_7,
    )
    assert res["ok"] is False
    assert state["mutations"] == []
    assert state["keyword_attrs"] == all_10


def test_provisioning_fails_closed_without_deleting_when_namespace_non_empty() -> None:
    nr = _load_nr()
    all_10 = [
        "Chief", "CardKey", "CardState", "Mvp",
        "KpiStatus", "SecurityStatus", "Program",
        "UseCaseId", "FeatureSetId", "FeatureId",
    ]
    state = {
        "exists": True,
        "retention_days": 30,
        "executions": 1,
        "keyword_attrs": list(all_10),
        "mutations": [],
    }
    res = nr.reconcile_namespace_search_attributes(
        namespace="fam-den",
        ns_state=state,
        used_attrs={"Chief", "CardKey", "CardState", "Mvp"},
    )
    assert res["ok"] is False
    assert state["mutations"] == []
    assert state["keyword_attrs"] == all_10


def test_nexus_capability_probe_records_fallback_and_verified_verdicts() -> None:
    nr = _load_nr()

    # Callback unverified -> fallback-start-and-signal
    res_fb = nr.probe_nexus_capability(
        source_ns="orch",
        target_ns="fam-den",
        endpoint_creator=lambda s, t: {"ok": True, "endpoint": f"{s}-to-{t}"},
        invoker=lambda ep: {"ok": True, "callback_verified": False},
    )
    assert res_fb["verdict"] == "fallback-start-and-signal"

    # Callback verified -> nexus-verified
    res_ok = nr.probe_nexus_capability(
        source_ns="orch",
        target_ns="fam-den",
        endpoint_creator=lambda s, t: {"ok": True, "endpoint": f"{s}-to-{t}"},
        invoker=lambda ep: {"ok": True, "callback_verified": True},
    )
    assert res_ok["verdict"] == "nexus-verified"


def test_namespace_registry_check_workflow_runs_in_time_skipping_env() -> None:
    nr = _load_nr()

    @activity.defn(name="search_attribute_scan_activity")
    async def stub_scan(_src: str) -> list[str]:
        return ["Chief", "CardKey", "CardState", "Mvp"]

    @activity.defn(name="search_attribute_reconcile_activity")
    async def stub_reconcile(ns: str, _used: list[str]) -> dict[str, Any]:
        return {"ok": True, "namespace": ns, "freed": ["UseCaseId", "FeatureSetId", "FeatureId", "Unused1"], "registered": ["productGroup", "product", "featureset", "feature"]}

    @activity.defn(name="nexus_probe_activity")
    async def stub_nexus(src: str, tgt: str) -> dict[str, Any]:
        return {"source": src, "target": tgt, "verdict": "fallback-start-and-signal"}

    async def _run() -> dict[str, Any]:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="plt-ns-reg-test",
                workflows=[nr.NamespaceRegistryCheckWorkflow],
                activities=[stub_scan, stub_reconcile, stub_nexus],
            ):
                return await env.client.execute_workflow(
                    nr.NamespaceRegistryCheckWorkflow.run,
                    {"namespace": "fam-den", "src_dir": "src/orchestrator"},
                    id="plt-namespace-registry-fam-den",
                    task_queue="plt-ns-reg-test",
                )

    out = asyncio.run(_run())
    assert out["ok"] is True
    assert out["namespace"] == "fam-den"
    assert out["nexus_verdict"] == "fallback-start-and-signal"
