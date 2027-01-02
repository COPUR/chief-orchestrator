"""TDD acceptance, unit, and Temporal time-skipping journey tests for PLT-748 family namespace cutover.

Trace: PLT-748 / UC-PLT-748 / PLT-FS-748 / PLT-F-748.
Zero live Temporal connections, zero new runtime dependencies, zero Redis.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import pathlib
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

from orchestrator import config as C  # noqa: E402
from orchestrator import debt_escalation as DE  # noqa: E402
from orchestrator import worker as W  # noqa: E402

FEATURE_PATH = REPO_ROOT / "features" / "family_namespace_cutover.feature"


def test_plt_748_gherkin_feature_declares_all_three_scenarios() -> None:
    """Gherkin source of truth defines all three PLT-748 acceptance scenarios."""
    assert FEATURE_PATH.is_file(), f"Missing Gherkin feature: {FEATURE_PATH}"
    text = FEATURE_PATH.read_text(encoding="utf-8")
    for token in (
        "@PLT-748",
        "@UC-PLT-748",
        "@PLT-FS-748",
        "@PLT-F-748",
        "Scenario: Family resolves to dedicated Temporal namespace",
        "Scenario: Fail closed when search attributes are missing",
        "Scenario: Change-only intake polling skips idle scans",
    ):
        assert token in text, f"Missing expected Gherkin token: {token}"


def test_config_family_namespace_env_safe_defaults_and_validation(tmp_path: pathlib.Path) -> None:
    """Twelve-Factor config loader defaults safely to agentops and rejects malformed namespace names."""
    defaults = C.family_namespace_env({})
    assert defaults["default_namespace"] == "agentops"
    assert defaults["cutover_enabled_families"] == set()
    assert "RoutingTier" in defaults["required_search_attributes"]
    assert "RoutingModel" in defaults["required_search_attributes"]
    assert "Chief" in defaults["required_search_attributes"]

    custom = C.family_namespace_env(
        {
            "FAMILY_NAMESPACE_CUTOVER_FAMILIES": "DEN,PLT",
            "FAMILY_NAMESPACE_OVERRIDES": "DEN=fam-den-v2",
            "FAMILY_NAMESPACE_CUTOVER_STATE_PATH": str(tmp_path / "cutover.json"),
            "INTAKE_CHANGE_ONLY_STATE_PATH": str(tmp_path / "digest.json"),
        }
    )
    assert custom["cutover_enabled_families"] == {"DEN", "PLT"}
    assert custom["registry_overrides"] == {"DEN": "fam-den-v2"}

    with pytest.raises(ValueError, match="namespace"):
        C.family_namespace_env({"FAMILY_NAMESPACE_OVERRIDES": "DEN=BAD_NAME!"})


def test_family_resolves_to_dedicated_namespace_after_sa_verification_and_rolls_back_to_agentops(
    tmp_path: pathlib.Path,
) -> None:
    """Scenario 1 + FP4: Enabled family resolves to dedicated fam-* namespace (not agentops) and supports clean rollback."""
    from orchestrator import namespace_cutover as NC

    orch_cfg = C.load(env={})
    state_path = tmp_path / "cutover-state.json"
    store = NC.CutoverStateStore(state_path)
    env_cfg = C.family_namespace_env({"FAMILY_NAMESPACE_CUTOVER_STATE_PATH": str(state_path)})
    registry = NC.build_family_namespace_registry(orch_cfg, env_cfg=env_cfg, state_store=store)

    # Safe default: before activation, DEN stays on agentops
    pre = NC.resolve_family_namespace("DEN", registry=registry)
    assert pre["namespace"] == "agentops"
    assert pre["mode"] == "shared_agentops"
    assert pre["uses_agentops"] is True

    # Unknown family fails closed
    with pytest.raises(NC.NamespaceConfigError):
        NC.resolve_family_namespace("UNKNOWN_FAM", registry=registry)

    # Activate DEN cutover with all required search attributes present
    required = list(env_cfg["required_search_attributes"])
    act_res = store.activate_family_cutover(
        "DEN",
        registry=registry,
        inspector=lambda ns: {"exists": True, "attributes": {k: "Keyword" for k in required}},
    )
    assert act_res["activated"] is True
    assert act_res["active_namespace"] == "fam-den"
    assert act_res["verified_sa"] is True

    # Rebuild registry with active cutover state -> DEN resolves to fam-den, NOT agentops
    reg_after = NC.build_family_namespace_registry(orch_cfg, env_cfg=env_cfg, state_store=store)
    resolved = NC.resolve_family_namespace("DEN", registry=reg_after, verified_namespaces={"fam-den"})
    assert resolved["namespace"] == "fam-den"
    assert resolved["mode"] == "dedicated_family"
    assert resolved["uses_agentops"] is False

    # Clean rollback returns DEN to agentops
    rb = store.rollback_family_cutover("DEN", registry=reg_after, reason="pilot_rollback")
    assert rb["rolled_back"] is True
    assert rb["active_namespace"] == "agentops"
    reg_rb = NC.build_family_namespace_registry(orch_cfg, env_cfg=env_cfg, state_store=store)
    assert NC.resolve_family_namespace("DEN", registry=reg_rb)["namespace"] == "agentops"


def test_fail_closed_when_search_attributes_missing_records_debt_without_affecting_existing(
    tmp_path: pathlib.Path,
) -> None:
    """Scenario 2: Missing required routing search attributes refuse cutover activation and record actionable debt."""
    from orchestrator import namespace_cutover as NC

    orch_cfg = C.load(env={})
    state_path = tmp_path / "cutover-state.json"
    debt_path = tmp_path / "debt.jsonl"
    store = NC.CutoverStateStore(state_path)
    debt_store = DE.DebtLedgerStore(debt_path)
    env_cfg = C.family_namespace_env(
        {
            "FAMILY_NAMESPACE_CUTOVER_STATE_PATH": str(state_path),
            "FAMILY_NAMESPACE_DEBT_LEDGER_PATH": str(debt_path),
        }
    )
    registry = NC.build_family_namespace_registry(orch_cfg, env_cfg=env_cfg, state_store=store)

    # Target namespace fam-opf is missing RoutingTier, RoutingModel, RoutingBand
    partial_attrs = {"Chief": "Keyword", "CardKey": "Keyword", "Program": "Keyword"}
    res = store.activate_family_cutover(
        "OPF",
        registry=registry,
        inspector=lambda ns: {"exists": True, "attributes": partial_attrs},
        debt_store=debt_store,
    )
    assert res["activated"] is False
    assert res["active_namespace"] == "agentops"
    assert "RoutingTier" in res["missing_attributes"]
    assert "RoutingModel" in res["missing_attributes"]
    assert res["debt_id"]

    open_debt = debt_store.open_debt_for(family="OPF")
    assert len(open_debt) == 1
    assert open_debt[0]["gate"] == "namespace_cutover"
    assert "namespace_sa_missing:fam-opf" in open_debt[0]["finding"]

    # Existing state remains safely on agentops
    reg_after = NC.build_family_namespace_registry(orch_cfg, env_cfg=env_cfg, state_store=store)
    assert NC.resolve_family_namespace("OPF", registry=reg_after)["namespace"] == "agentops"

    # Unverified dedicated namespace also fails closed if resolved with verified_namespaces constraint
    forced_entry = NC.FamilyNamespaceEntry("OPF", "fam-opf", "agentops", "chief-opf", cutover_enabled=True)
    with pytest.raises(NC.NamespaceVerificationError):
        NC.resolve_family_namespace("OPF", registry={"OPF": forced_entry}, verified_namespaces=set())


def test_change_only_intake_polling_short_circuits_idle_scans_and_reparses_on_change(
    tmp_path: pathlib.Path,
) -> None:
    """Scenario 3: Unchanged intake directory short-circuits without re-parsing; modified/new file triggers parse."""
    from orchestrator import namespace_cutover as NC

    intake_dir = tmp_path / "intake"
    intake_dir.mkdir()
    (intake_dir / "order-1.md").write_text("Card: PLT-748\n", encoding="utf-8")
    digest_state = tmp_path / "intake-digest.json"

    poller = NC.ChangeOnlyIntakePoller(digest_state)
    parse_calls: list[list[str]] = []

    def parser(files: list[pathlib.Path]) -> list[str]:
        names = [p.name for p in files]
        parse_calls.append(names)
        return names

    # First poll: directory is new -> parses once
    r1 = poller.poll_directory(intake_dir, parse_fn=parser)
    assert r1["changed"] is True
    assert r1["skipped"] is False
    assert r1["parsed_count"] == 1
    assert len(parse_calls) == 1

    # Second poll with unchanged contents -> short-circuits with 0 parse calls
    r2 = poller.poll_directory(intake_dir, parse_fn=parser)
    assert r2["changed"] is False
    assert r2["skipped"] is True
    assert r2["parsed_count"] == 0
    assert len(parse_calls) == 1

    # Add a second file -> digest changes -> re-parses
    (intake_dir / "order-2.md").write_text("Card: DEN-99\n", encoding="utf-8")
    r3 = poller.poll_directory(intake_dir, parse_fn=parser)
    assert r3["changed"] is True
    assert r3["skipped"] is False
    assert r3["parsed_count"] == 2
    assert len(parse_calls) == 2

    # Fourth poll unchanged -> skips again
    r4 = poller.poll_directory(intake_dir, parse_fn=parser)
    assert r4["skipped"] is True
    assert len(parse_calls) == 2


def test_temporal_workflows_end_to_end_cutover_rollback_and_change_only_poll_journey(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Temporal time-skipping journey: FamilyNamespaceCutoverWorkflow (activate + query + rollback), ChangeOnlyIntakePollWorkflow, worker registration, and schedule."""
    from orchestrator import namespace_cutover as NC

    # Verify worker registration
    assert NC.FamilyNamespaceCutoverWorkflow in W.WORKFLOWS
    assert NC.ChangeOnlyIntakePollWorkflow in W.WORKFLOWS
    for act in (
        NC.namespace_cutover_preflight_activity,
        NC.namespace_cutover_rollback_activity,
        NC.change_only_intake_poll_activity,
        NC.namespace_start_family_workflow_activity,
    ):
        assert act in W.ACTS

    state_path = tmp_path / "cutover.json"
    digest_path = tmp_path / "digest.json"
    debt_path = tmp_path / "debt.jsonl"
    intake_dir = tmp_path / "orders"
    intake_dir.mkdir()
    (intake_dir / "a.md").write_text("Card: PLT-1\n", encoding="utf-8")

    monkeypatch.setenv("FAMILY_NAMESPACE_CUTOVER_STATE_PATH", str(state_path))
    monkeypatch.setenv("INTAKE_CHANGE_ONLY_STATE_PATH", str(digest_path))
    monkeypatch.setenv("FAMILY_NAMESPACE_DEBT_LEDGER_PATH", str(debt_path))

    required = list(C.family_namespace_env()["required_search_attributes"])
    started_dispatches: list[dict] = []
    parsed_batches: list[int] = []

    def fake_inspector(ns: str) -> dict:
        if ns == "fam-den":
            return {"exists": True, "attributes": {k: "Keyword" for k in required}}
        return {"exists": True, "attributes": {"Chief": "Keyword"}}

    NC.set_namespace_cutover_hooks(
        sa_inspector=fake_inspector,
        debt_store=DE.DebtLedgerStore(debt_path),
        workflow_starter=lambda ns, fam, wf_id, payload: (
            started_dispatches.append({"namespace": ns, "family": fam, "workflow_id": wf_id})
            or {"started": True, "namespace": ns, "workflow_id": wf_id}
        ),
        intake_parser=lambda files: (parsed_batches.append(len(files)) or [p.name for p in files]),
    )
    try:
        async def _run_journey():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
                    async with Worker(
                        env.client,
                        task_queue="chief-plt",
                        workflows=[NC.FamilyNamespaceCutoverWorkflow, NC.ChangeOnlyIntakePollWorkflow],
                        activities=[
                            NC.namespace_cutover_preflight_activity,
                            NC.namespace_cutover_rollback_activity,
                            NC.change_only_intake_poll_activity,
                            NC.namespace_start_family_workflow_activity,
                        ],
                        activity_executor=ex,
                    ):
                        # 1. Cutover workflow for DEN succeeds and starts workflow in fam-den (not agentops)
                        den_out = await env.client.execute_workflow(
                            NC.FamilyNamespaceCutoverWorkflow.run,
                            {"family": "DEN", "start_workflow_id": "chief-den-test", "start_payload": {"card": "DEN-1"}},
                            id="/plt/namespace-cutover/orchestrator/v01/den-cutover",
                            task_queue="chief-plt",
                        )
                        # 2. Cutover workflow for MSF fails closed on missing SAs and records debt
                        msf_out = await env.client.execute_workflow(
                            NC.FamilyNamespaceCutoverWorkflow.run,
                            {"family": "MSF"},
                            id="/plt/namespace-cutover/orchestrator/v01/msf-cutover",
                            task_queue="chief-plt",
                        )
                        # 3. Rollback DEN cleanly back to agentops
                        rb_out = await env.client.execute_workflow(
                            NC.FamilyNamespaceCutoverWorkflow.run,
                            {"family": "DEN", "action": "rollback", "reason": "canary_revert"},
                            id="/plt/namespace-cutover/orchestrator/v01/den-rollback",
                            task_queue="chief-plt",
                        )
                        # 4. Change-only intake poll workflow: tick 1 parses, tick 2 skips idle
                        poll1 = await env.client.execute_workflow(
                            NC.ChangeOnlyIntakePollWorkflow.run,
                            {"directory": str(intake_dir)},
                            id="/plt/namespace-cutover/orchestrator/v01/poll-1",
                            task_queue="chief-plt",
                        )
                        poll2 = await env.client.execute_workflow(
                            NC.ChangeOnlyIntakePollWorkflow.run,
                            {"directory": str(intake_dir)},
                            id="/plt/namespace-cutover/orchestrator/v01/poll-2",
                            task_queue="chief-plt",
                        )
                        return den_out, msf_out, rb_out, poll1, poll2

        den_out, msf_out, rb_out, poll1, poll2 = asyncio.run(_run_journey())
    finally:
        NC.clear_namespace_cutover_hooks()

    assert den_out["activated"] is True
    assert den_out["active_namespace"] == "fam-den"
    assert started_dispatches == [{"namespace": "fam-den", "family": "DEN", "workflow_id": "chief-den-test"}]

    assert msf_out["activated"] is False
    assert msf_out["active_namespace"] == "agentops"
    assert DE.DebtLedgerStore(debt_path).open_debt_for(family="MSF")

    assert rb_out["rolled_back"] is True
    assert rb_out["active_namespace"] == "agentops"

    assert poll1["changed"] is True and poll1["skipped"] is False
    assert poll2["changed"] is False and poll2["skipped"] is True
    assert parsed_batches == [1]

    # Schedule ensure idempotent with SKIP overlap
    fake_client = MagicMock()
    fake_client.create_schedule = AsyncMock(side_effect=[None, RuntimeError("already exists")])
    s1 = asyncio.run(NC.ensure_namespace_cutover_schedule(fake_client))
    s2 = asyncio.run(NC.ensure_namespace_cutover_schedule(fake_client))
    assert s1["overlap_policy"] == "SKIP" and s1["already_exists"] is False
    assert s2["already_exists"] is True


def test_sa_inspector_errors_missing_namespace_temporal_probe_and_missing_dir(tmp_path: pathlib.Path) -> None:
    """Covers inspector exceptions, non-existent namespace debt recording, Temporal client SA probe, and missing intake dir."""
    from orchestrator import namespace_cutover as NC

    debt_store = DE.DebtLedgerStore(tmp_path / "err-debt.jsonl")

    ver_exc, d1 = NC.verify_namespace_search_attributes(
        "fam-cbdc",
        inspector=lambda ns: (_ for _ in ()).throw(RuntimeError("rpc unavailable")),
        family="CBDC",
        debt_store=debt_store,
    )
    assert ver_exc.ok is False and d1

    ver_missing, d2 = NC.verify_namespace_search_attributes(
        "fam-lend",
        inspector=lambda ns: {"exists": False, "attributes": {}},
        family="LEND",
        debt_store=debt_store,
    )
    assert ver_missing.ok is False and d2

    # Mocked Temporal workflow_service + operator_service probe
    fake_client = MagicMock()
    fake_client.workflow_service.describe_namespace = AsyncMock(return_value=MagicMock())
    sa_resp = MagicMock()
    sa_resp.custom_attributes = {"Chief": 1, "RoutingTier": 1}
    fake_client.operator_service.list_search_attributes = AsyncMock(return_value=sa_resp)
    probe = asyncio.run(NC.inspect_temporal_namespace_attributes(fake_client, "fam-plt"))
    assert probe["exists"] is True and set(probe["attributes"].keys()) == {"Chief", "RoutingTier"}

    # Missing intake directory produces deterministic digest with 0 files
    snap = NC.compute_directory_digest(tmp_path / "no-such-dir")
    assert snap["file_count"] == 0 and len(snap["digest"]) == 64

    with pytest.raises(NC.NamespaceConfigError):
        NC.CutoverStateStore(tmp_path / "st.json").rollback_family_cutover("NO_FAM", registry={})

