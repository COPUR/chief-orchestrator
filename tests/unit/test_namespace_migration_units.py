"""Red-first TDD unit and Temporal journey tests for ORCH-81 (ADR-027):
Temporal namespace routing per family + running-workflow state hand-off migration +
agentops read-only archive + business-readable workflow IDs.

Trace: ORCH-81 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-81
Gherkin: features/backlog/orch_81.feature
"""

from __future__ import annotations

import ast
import asyncio
import copy
import hashlib
import json
import pathlib
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
import yaml
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import auth, config as cfg_mod

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "backlog" / "orch_81.feature"


def test_orch_81_gherkin_feature_parses_with_traceability():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "features/backlog/orch_81.feature missing"
    raw_text = FEATURE_PATH.read_text(encoding="utf-8")
    doc = Parser().parse(raw_text)
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@ORCH-81", "@UC-ORCH-BACKLOG", "@ORCH-FS-BACKLOG", "@ORCH-F-81", "@ADR-027"} <= tags
    scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert len(scenarios) >= 4
    assert "is implemented as described" not in raw_text
    assert "handles that input" not in raw_text


def test_single_loader_namespace_routing_migration_defaults_env_and_fail_closed_validation(tmp_path):
    cfg = cfg_mod.load(None, env={})
    nm = cfg["namespace_routing_migration"]
    assert nm["enabled"] is True
    assert nm["archive_namespace"] == "agentops"
    assert nm["agentops_read_only_archive"] is True
    assert nm["enforce_readable_workflow_ids"] is True
    assert nm["family_namespaces"]["ORCH"] == "orch"
    assert nm["family_namespaces"]["PLT"] == "fam-plt"
    assert nm["family_namespaces"]["DEN"] == "fam-den"
    assert nm["ledger_dir"].endswith("var/namespace-migration/handoffs")
    assert nm["audit_log"].endswith("var/namespace-migration/audit.jsonl")
    assert nm["io_budget"]["max_network_calls"] == 0

    custom_ledger = tmp_path / "handoffs"
    custom_audit = tmp_path / "ns-audit.jsonl"
    cfg_env = cfg_mod.load(
        None,
        env={
            "CHIEF_NS_MIGRATION_LEDGER_DIR": str(custom_ledger),
            "CHIEF_NS_MIGRATION_AUDIT_LOG": str(custom_audit),
            "CHIEF_NS_MIGRATION_ARCHIVE_READ_ONLY": "true",
        },
    )
    assert cfg_env["namespace_routing_migration"]["ledger_dir"] == str(custom_ledger)
    assert cfg_env["namespace_routing_migration"]["audit_log"] == str(custom_audit)

    for bad_env in (
        {"CHIEF_NS_MIGRATION_ARCHIVE_READ_ONLY": "false"},
        {"CHIEF_NS_MIGRATION_ARCHIVE_READ_ONLY": "maybe"},
    ):
        with pytest.raises(cfg_mod.ConfigError):
            cfg_mod.load(None, env=bad_env)

    invalid_patches = [
        ({"namespace_routing_migration": {"enabled": False}}, "namespace_routing_migration.enabled"),
        ({"namespace_routing_migration": {"agentops_read_only_archive": False}}, "agentops_read_only_archive"),
        ({"namespace_routing_migration": {"enforce_readable_workflow_ids": False}}, "enforce_readable_workflow_ids"),
        ({"namespace_routing_migration": {"archive_namespace": "BAD_NS!"}}, "archive_namespace"),
        ({"namespace_routing_migration": {"family_namespaces": {"PLT": "agentops"}}}, "family_namespaces"),
        ({"namespace_routing_migration": {"family_namespaces": {"PLT": "BAD!"}}}, "family_namespaces"),
        ({"namespace_routing_migration": {"ledger_dir": ""}}, "ledger_dir"),
        ({"namespace_routing_migration": {"audit_log": "  "}}, "audit_log"),
        ({"namespace_routing_migration": {"io_budget": {"max_reads": 0}}}, "max_reads"),
        ({"namespace_routing_migration": {"io_budget": {"max_network_calls": 1}}}, "max_network_calls"),
    ]
    for patch, match in invalid_patches:
        bad = tmp_path / f"bad-{hashlib.sha1(json.dumps(patch, sort_keys=True).encode()).hexdigest()[:8]}.yaml"
        bad.write_text(yaml.safe_dump(patch), encoding="utf-8")
        with pytest.raises(cfg_mod.ConfigError, match=match):
            cfg_mod.load(path=bad, env={})


def test_readable_workflow_ids_and_per_family_routing_with_agentops_read_only_archive(tmp_path):
    from orchestrator import namespace_migration as NM

    wf_id = NM.format_readable_workflow_id(
        family="PLT",
        use_case="namespace-routing",
        feature_set="temporal-platform",
        mvp="mvp-1",
        feature="family-cutover",
        version="v01",
        activity_slug="dispatch-order",
    )
    assert wf_id == "/plt/namespace-routing/temporal-platform/mvp-1/family-cutover/v01/dispatch-order"
    parsed = NM.parse_readable_workflow_id(wf_id)
    assert parsed["family"] == "plt"
    assert parsed["mvp"] == "mvp-1"
    assert parsed["version"] == "v01"
    assert parsed["activity"] == "dispatch-order"

    # Reject hashes, card numbers, PR numbers, uppercase, wrong segment counts
    for bad_wf_id in (
        "chief-plt-f1knnzfa",
        "/plt/namespace-routing/temporal-platform/mvp-1/orch-81/v01/dispatch",
        "/plt/namespace-routing/temporal-platform/mvp-1/pr-283/v01/dispatch",
        "/plt/namespace-routing/temporal-platform/mvp-1/a4428e9f/v01/dispatch",
        "/PLT/namespace-routing/temporal-platform/mvp-1/family-cutover/v01/dispatch",
        "/plt/namespace-routing/temporal-platform/v1/family-cutover/v01/dispatch",
        "/plt/too-few-segments",
    ):
        with pytest.raises(NM.NamespaceMigrationError) as exc:
            NM.parse_readable_workflow_id(bad_wf_id)
        assert exc.value.code == "invalid_readable_workflow_id"

    cfg = cfg_mod.load(
        None,
        env={
            "CHIEF_NS_MIGRATION_LEDGER_DIR": str(tmp_path / "handoffs"),
            "CHIEF_NS_MIGRATION_AUDIT_LOG": str(tmp_path / "audit.jsonl"),
        },
    )["namespace_routing_migration"]
    actor = {"user": "chief-plt", "role": "orchestrator"}
    verified_ns = {"orch", "fam-plt", "fam-den"}

    routed_orch = NM.route_new_workflow(
        cfg,
        family="ORCH",
        workflow_id="/orch/decision-sovereignty/governance-core/mvp-1/namespace-isolation/v01/run-cycle",
        verified_namespaces=verified_ns,
        actor=actor,
    )
    assert routed_orch["target_namespace"] == "orch"
    assert routed_orch["task_queue"] == "chief-orch"
    assert routed_orch["archive_namespace_read_only"] is True

    # Direct start in agentops archive fails closed; read-only archive query is allowed
    with pytest.raises(NM.NamespaceMigrationError) as exc:
        NM.assert_namespace_writable(cfg, namespace="agentops")
    assert exc.value.code == "agentops_archive_read_only"

    archive_read = NM.describe_archive_access(cfg, namespace="agentops", operation="read_history", actor=actor)
    assert archive_read["allowed"] is True
    assert archive_read["read_only"] is True
    with pytest.raises(NM.NamespaceMigrationError) as exc:
        NM.describe_archive_access(cfg, namespace="agentops", operation="start_workflow", actor=actor)
    assert exc.value.code == "agentops_archive_read_only"

    # Family mismatch between workflow_id prefix and target family fails closed
    with pytest.raises(NM.NamespaceMigrationError) as exc:
        NM.route_new_workflow(
            cfg,
            family="DEN",
            workflow_id=wf_id,
            verified_namespaces=verified_ns,
            actor=actor,
        )
    assert exc.value.code == "workflow_id_family_mismatch"

    # Unverified target namespace fails closed
    with pytest.raises(NM.NamespaceMigrationError) as exc:
        NM.route_new_workflow(
            cfg,
            family="OPF",
            workflow_id="/opf/open-finance/consent-core/mvp-1/token-exchange/v01/execute",
            verified_namespaces=verified_ns,
            actor=actor,
        )
    assert exc.value.code == "target_namespace_unverified"


def test_temporal_journey_migrates_running_workflow_by_state_handoff_without_lost_work_or_double_execution(tmp_path):
    from orchestrator import namespace_migration as NM

    cfg = cfg_mod.load(
        None,
        env={
            "CHIEF_NS_MIGRATION_LEDGER_DIR": str(tmp_path / "handoffs"),
            "CHIEF_NS_MIGRATION_AUDIT_LOG": str(tmp_path / "audit.jsonl"),
        },
    )["namespace_routing_migration"]
    actor = {"user": "eng-lead", "role": "lead"}

    # Simulated in-memory control plane proving exact order: read -> start in family -> terminate agentops
    agentops_running: dict[str, dict] = {
        "legacy-den-feed-loop": {
            "run_id": "run-legacy-001",
            "status": "RUNNING",
            "workflow_type": "ChiefFamilyLoopWorkflow",
            "state": {"cursor": 42, "active_branch": "feat/clean-slice", "pending_signals": ["refresh"]},
        }
    }
    family_started: list[dict] = []
    terminated_log: list[dict] = []
    fail_first_terminate = {"armed": True}

    def reader(ns: str, wf_id: str) -> dict:
        assert ns == "agentops"
        return copy.deepcopy(agentops_running[wf_id])

    def starter(ns: str, task_queue: str, wf_id: str, wf_type: str, payload: dict) -> dict:
        new_run_id = f"fam-run-{len(family_started) + 1:03d}"
        rec = {
            "namespace": ns,
            "task_queue": task_queue,
            "workflow_id": wf_id,
            "workflow_type": wf_type,
            "run_id": new_run_id,
            "payload": copy.deepcopy(payload),
        }
        family_started.append(rec)
        return {"run_id": new_run_id}

    def terminator(ns: str, wf_id: str, run_id: str, reason: str) -> None:
        assert ns == "agentops"
        if fail_first_terminate["armed"]:
            fail_first_terminate["armed"] = False
            raise RuntimeError("transient_terminate_rpc_timeout")
        agentops_running[wf_id]["status"] = "TERMINATED"
        terminated_log.append({"namespace": ns, "workflow_id": wf_id, "run_id": run_id, "reason": reason})

    NM.set_namespace_migration_hooks(
        state_reader=reader,
        family_starter=starter,
        archive_terminator=terminator,
        verified_namespaces={"fam-den", "fam-plt", "orch"},
    )
    try:
        target_wf_id = "/den/backlog-delivery/autonomous-chief/mvp-1/family-loop/v01/handoff-resume"

        async def _run_wf():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                tq = f"orch81-test-{uuid.uuid4().hex[:8]}"
                with ThreadPoolExecutor(max_workers=2) as pool:
                    async with Worker(
                        env.client,
                        task_queue=tq,
                        workflows=[NM.FamilyWorkflowMigrationWorkflow],
                        activities=[NM.migrate_running_workflow_handoff_activity],
                        activity_executor=pool,
                    ):
                        return await env.client.execute_workflow(
                            NM.FamilyWorkflowMigrationWorkflow.run,
                            {
                                "nm_cfg": cfg,
                                "family": "DEN",
                                "source_workflow_id": "legacy-den-feed-loop",
                                "target_workflow_id": target_wf_id,
                                "actor": actor,
                            },
                            id=f"orch81-wf-{uuid.uuid4().hex[:8]}",
                            task_queue=tq,
                        )

        # Activity attempt 1 starts in fam-den, then hits transient_terminate_rpc_timeout;
        # Temporal retries activity attempt 2, which sees the durable pending ledger and finishes
        # terminating agentops WITHOUT starting a second copy in fam-den (zero double execution!).
        res = asyncio.run(_run_wf())
        assert res["status"] == "migrated_by_state_handoff"
        assert res["idempotent_replay"] is False
        assert res["source_namespace"] == "agentops"
        assert res["target_namespace"] == "fam-den"
        assert res["target_workflow_id"] == target_wf_id
        assert len(family_started) == 1, "Must NEVER double-start target workflow on retry"
        assert len(terminated_log) == 1, "Must terminate agentops source copy exactly once"
        assert family_started[0]["payload"]["handoff_state"] == {
            "cursor": 42,
            "active_branch": "feat/clean-slice",
            "pending_signals": ["refresh"],
        }
        assert "migrated_by_state_handoff_to:fam-den:" in terminated_log[0]["reason"]

        # Re-running the exact same migration is an idempotent no-op
        replay = NM.migrate_running_workflow_handoff(
            cfg,
            family="DEN",
            source_workflow_id="legacy-den-feed-loop",
            target_workflow_id=target_wf_id,
            state_reader=reader,
            family_starter=starter,
            archive_terminator=terminator,
            verified_namespaces={"fam-den"},
            actor=actor,
        )
        assert replay["idempotent_replay"] is True
        assert len(family_started) == 1
        assert len(terminated_log) == 1
    finally:
        NM.clear_namespace_migration_hooks()


def test_negative_non_running_source_rbac_tamper_detection_io_budget_and_hygiene(tmp_path):
    from orchestrator import namespace_migration as NM

    cfg = cfg_mod.load(
        None,
        env={
            "CHIEF_NS_MIGRATION_LEDGER_DIR": str(tmp_path / "handoffs"),
            "CHIEF_NS_MIGRATION_AUDIT_LOG": str(tmp_path / "audit.jsonl"),
        },
    )["namespace_routing_migration"]
    lead = {"user": "eng-lead", "role": "lead"}
    orch = {"user": "chief-plt", "role": "orchestrator"}
    viewer = {"user": "auditor", "role": "viewer"}

    # RBAC checks
    assert auth.can("lead", "namespace.migration.route") is True
    assert auth.can("lead", "namespace.migration.handoff") is True
    assert auth.can("lead", "namespace.migration.read") is True
    assert auth.can("orchestrator", "namespace.migration.route") is True
    assert auth.can("orchestrator", "namespace.migration.read") is True
    assert auth.can("orchestrator", "namespace.migration.handoff") is False
    assert auth.can("viewer", "namespace.migration.read") is False

    with pytest.raises(PermissionError):
        NM.route_new_workflow(
            cfg,
            family="PLT",
            workflow_id="/plt/ns/core/mvp-1/route/v01/start",
            verified_namespaces={"fam-plt"},
            actor=viewer,
        )
    with pytest.raises(PermissionError):
        NM.migrate_running_workflow_handoff(
            cfg,
            family="PLT",
            source_workflow_id="wf-1",
            target_workflow_id="/plt/ns/core/mvp-1/route/v01/handoff",
            state_reader=lambda ns, wid: {},
            family_starter=lambda *a: {},
            archive_terminator=lambda *a: None,
            verified_namespaces={"fam-plt"},
            actor=orch,
        )

    # Non-running source workflow in agentops cannot be live-migrated
    with pytest.raises(NM.NamespaceMigrationError) as exc:
        NM.migrate_running_workflow_handoff(
            cfg,
            family="PLT",
            source_workflow_id="wf-completed",
            target_workflow_id="/plt/ns/core/mvp-1/route/v01/handoff",
            state_reader=lambda ns, wid: {"run_id": "r1", "status": "COMPLETED", "workflow_type": "Wf", "state": {}},
            family_starter=lambda *a: {},
            archive_terminator=lambda *a: None,
            verified_namespaces={"fam-plt"},
            actor=lead,
        )
    assert exc.value.code == "source_workflow_not_running"

    # Persist one clean migration, then verify read + tamper detection on ledger & audit chain
    migrated = NM.migrate_running_workflow_handoff(
        cfg,
        family="PLT",
        source_workflow_id="wf-live-plt",
        target_workflow_id="/plt/ns/core/mvp-1/route/v01/handoff",
        state_reader=lambda ns, wid: {
            "run_id": "run-plt-1",
            "status": "RUNNING",
            "workflow_type": "PltWorkflow",
            "state": {"step": "verify"},
        },
        family_starter=lambda *a: {"run_id": "fam-plt-run-1"},
        archive_terminator=lambda *a: None,
        verified_namespaces={"fam-plt"},
        actor=lead,
    )
    read_back = NM.read_handoff_record(cfg, handoff_key=migrated["handoff_key"], actor=orch)
    assert read_back["handoff_sha256"] == migrated["handoff_sha256"]
    assert NM.verify_audit_chain(cfg, actor=orch)["entries"] == 1

    handoff_file = tmp_path / "handoffs" / f"{migrated['handoff_key']}.json"
    tampered = json.loads(handoff_file.read_text(encoding="utf-8"))
    tampered["target_namespace"] = "agentops"
    handoff_file.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(NM.NamespaceMigrationError) as exc:
        NM.read_handoff_record(cfg, handoff_key=migrated["handoff_key"], actor=orch)
    assert exc.value.code == "handoff_record_tampered"

    audit_file = tmp_path / "audit.jsonl"
    audit_file.write_text(
        audit_file.read_text(encoding="utf-8").replace("fam-plt", "tampered-ns", 1),
        encoding="utf-8",
    )
    with pytest.raises(NM.NamespaceMigrationError) as exc:
        NM.verify_audit_chain(cfg, actor=orch)
    assert exc.value.code == "audit_chain_tampered"

    # I/O budget fail-closed
    tight_cfg = copy.deepcopy(cfg)
    tight_cfg["io_budget"]["max_writes"] = 0
    with pytest.raises(NM.NamespaceMigrationError) as exc:
        NM.migrate_running_workflow_handoff(
            tight_cfg,
            family="PLT",
            source_workflow_id="wf-budget",
            target_workflow_id="/plt/ns/core/mvp-1/route/v01/handoff",
            state_reader=lambda ns, wid: {
                "run_id": "run-plt-2",
                "status": "RUNNING",
                "workflow_type": "PltWorkflow",
                "state": {"step": "verify"},
            },
            family_starter=lambda *a: {"run_id": "fam-plt-run-2"},
            archive_terminator=lambda *a: None,
            verified_namespaces={"fam-plt"},
            actor=lead,
        )
    assert exc.value.code == "io_budget_exceeded"

    # Static hygiene: zero os.environ reads and zero network client imports
    mod_src = (ROOT / "src" / "orchestrator" / "namespace_migration.py").read_text(encoding="utf-8")
    tree = ast.parse(mod_src)
    assert "os.environ" not in mod_src
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in {"requests", "httpx", "urllib", "socket"}
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in {"requests", "httpx", "urllib", "socket"}
