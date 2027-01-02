"""Red-first TDD unit & Temporal Replayer/time-skipping journey tests for PLT-214:
Workflow reset to a chosen point and saga compensation.

Trace: PLT-214 / UC-PLT-98 / PLT-FS-49 / PLT-F143 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-214
Gherkin: features/backlog/plt_214.feature & tests/acceptance/features/plt/149_workflow_reset_saga_compensation.feature
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_214.feature"
PLT_FEATURE = ROOT / "tests" / "acceptance" / "features" / "plt" / "149_workflow_reset_saga_compensation.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-214-workflow-reset-saga-compensation.md"


def test_plt_214_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@UC-PLT-98", "@PLT-FS-49", "@PLT-F143", "@mvp-1", "@regression"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_workflow_reset_saga_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.workflow_reset_saga_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-214"
    assert defaults["default_namespace"] == "fam-plt"
    assert defaults["allowed_operator_roles"] == ("owner", "engineering-lead", "platform-operator")
    assert defaults["archive_branch_prefix"] == "archive/superseded"
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/workflow-recovery/reset-saga-compensation/mvp-1/reset-workflow-run/v01/execute-reset-compensation"
    )

    over = config.workflow_reset_saga_env(
        {
            "CHIEF_WF_RESET_ENABLED": "false",
            "CHIEF_WF_RESET_DEFAULT_NAMESPACE": "fam-den",
            "CHIEF_WF_RESET_ALLOWED_ROLES": "owner,sre-lead",
            "CHIEF_WF_RESET_ARCHIVE_BRANCH_PREFIX": "archive/reset",
        }
    )
    assert over["enabled"] is False
    assert over["default_namespace"] == "fam-den"
    assert over["allowed_operator_roles"] == ("owner", "sre-lead")
    assert over["archive_branch_prefix"] == "archive/reset"

    for bad_env in (
        {"CHIEF_WF_RESET_ENABLED": "maybe"},
        {"CHIEF_WF_RESET_DEFAULT_NAMESPACE": "bad namespace!"},
        {"CHIEF_WF_RESET_ALLOWED_ROLES": " , "},
        {"CHIEF_WF_RESET_ARCHIVE_BRANCH_PREFIX": "../bad"},
        {"CHIEF_WF_RESET_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.workflow_reset_saga_env(bad_env)


def test_dry_run_lists_reset_points_and_reverse_compensations_with_zero_mutations(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, workflow_reset_saga as wrs

    policy = wrs.WorkflowResetSagaPolicy.from_env(config.workflow_reset_saga_env({}))
    ledger = wrs.SagaLedgerStore(tmp_path / "ledger.json")
    ext = wrs.InMemoryExternalEffectsAdapter()
    temporal_port = wrs.InMemoryTemporalResetAdapter()

    temporal_port.seed_run(
        namespace="fam-plt",
        workflow_id="wf-plt-350",
        run_id="run-401",
        valid_reset_events=(4, 11, 18),
    )
    ext.seed_branch("COPUR/chief-orchestrator", "feat/plt_350-work", head_sha="a1b2c3d")
    ext.seed_pr("COPUR/chief-orchestrator", 401, branch="feat/plt_350-work", state="open")
    ext.seed_card("PLT-350", status="in-progress", previous_status="planned")

    ledger.register_side_effect(
        run_id="run-401",
        step_id="step-1-branch",
        after_event_id=18,
        kind="branch",
        target="COPUR/chief-orchestrator:feat/plt_350-work",
        metadata={"repository": "COPUR/chief-orchestrator", "branch": "feat/plt_350-work"},
    )
    ledger.register_side_effect(
        run_id="run-401",
        step_id="step-2-pr",
        after_event_id=18,
        kind="pull_request",
        target="COPUR/chief-orchestrator#401",
        metadata={"repository": "COPUR/chief-orchestrator", "pr_number": 401},
    )
    ledger.register_side_effect(
        run_id="run-401",
        step_id="step-3-card",
        after_event_id=18,
        kind="card_status",
        target="PLT-350",
        metadata={"card_key": "PLT-350", "restore_status": "planned"},
    )

    engine = wrs.WorkflowResetSagaEngine(
        policy=policy,
        ledger=ledger,
        external=ext,
        temporal_reset=temporal_port,
        audit_log_path=tmp_path / "audit.jsonl",
    )

    # Operator query lists valid reset points and side effects after each point
    points = engine.list_reset_points(namespace="fam-plt", workflow_id="wf-plt-350", run_id="run-401")
    assert [p["event_id"] for p in points] == [4, 11, 18]
    p18 = next(p for p in points if p["event_id"] == 18)
    assert [s["kind"] for s in p18["reverse_compensations"]] == ["card_status", "pull_request", "branch"]

    # CLI / command --dry-run previews reverse compensations with zero state mutations
    dry_res = engine.execute_reset(
        wrs.WorkflowResetRequest(
            reset_request_id="req-401",
            operator_role="platform-operator",
            namespace="fam-plt",
            workflow_id="wf-plt-350",
            run_id="run-401",
            card_key="PLT-350",
            target_event_id=18,
            reason="dry-run preview",
            dry_run=True,
        )
    )
    assert dry_res.ok is True
    assert dry_res.dry_run is True
    assert dry_res.compensation_order == ("card_status", "pull_request", "branch")
    assert dry_res.new_run_id is None
    assert temporal_port.reset_calls == []
    assert ext.prs[("COPUR/chief-orchestrator", 401)]["state"] == "open"
    assert ext.cards["PLT-350"]["status"] == "in-progress"
    assert ext.branches[("COPUR/chief-orchestrator", "feat/plt_350-work")]["archived"] is False


def test_live_reset_runs_reverse_compensations_preserves_history_and_syncs_dispatch_without_fake_failure(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, workflow_reset_saga as wrs

    policy = wrs.WorkflowResetSagaPolicy.from_env(config.workflow_reset_saga_env({}))
    ledger = wrs.SagaLedgerStore(tmp_path / "ledger.json")
    ext = wrs.InMemoryExternalEffectsAdapter()
    temporal_port = wrs.InMemoryTemporalResetAdapter()

    temporal_port.seed_run(
        namespace="fam-plt",
        workflow_id="wf-plt-351",
        run_id="run-402",
        valid_reset_events=(10, 22),
    )
    ext.seed_branch("COPUR/chief-orchestrator", "feat/plt_351-work", head_sha="b2c3d4e")
    ext.seed_pr("COPUR/chief-orchestrator", 402, branch="feat/plt_351-work", state="open")
    ext.seed_card("PLT-351", status="in-review", previous_status="planned")
    ext.seed_comment("PLT-351", "c-402", body="Forward status update")
    ext.seed_dispatch_record("PLT-351", run_id="run-402", state="dispatched")

    for step_id, kind, target, meta in (
        (
            "s1-branch",
            "branch",
            "COPUR/chief-orchestrator:feat/plt_351-work",
            {"repository": "COPUR/chief-orchestrator", "branch": "feat/plt_351-work"},
        ),
        (
            "s2-pr",
            "pull_request",
            "COPUR/chief-orchestrator#402",
            {"repository": "COPUR/chief-orchestrator", "pr_number": 402},
        ),
        (
            "s3-card",
            "card_status",
            "PLT-351",
            {"card_key": "PLT-351", "restore_status": "planned"},
        ),
        (
            "s4-comment",
            "comment",
            "PLT-351:c-402",
            {"card_key": "PLT-351", "comment_id": "c-402"},
        ),
    ):
        ledger.register_side_effect(
            run_id="run-402",
            step_id=step_id,
            after_event_id=22,
            kind=kind,
            target=target,
            metadata=meta,
        )

    engine = wrs.WorkflowResetSagaEngine(
        policy=policy,
        ledger=ledger,
        external=ext,
        temporal_reset=temporal_port,
        audit_log_path=tmp_path / "audit.jsonl",
    )

    live_res = engine.execute_reset(
        wrs.WorkflowResetRequest(
            reset_request_id="req-402",
            operator_role="owner",
            namespace="fam-plt",
            workflow_id="wf-plt-351",
            run_id="run-402",
            card_key="PLT-351",
            target_event_id=22,
            reason="rewind after mid-chain failure",
            dry_run=False,
        )
    )
    assert live_res.ok is True
    assert live_res.compensation_order == ("comment", "card_status", "pull_request", "branch")
    assert ext.execution_trace == ["comment:c-402", "card_status:PLT-351", "pull_request:402", "branch:feat/plt_351-work"]
    assert live_res.new_run_id is not None and live_res.new_run_id.startswith("run-402-reset-")
    # Non-destructive preservation of history: original Temporal run history, commits, PR, comment, and dispatch sync
    assert "run-402" in temporal_port.runs[("fam-plt", "wf-plt-351")]
    assert live_res.new_run_id in temporal_port.runs[("fam-plt", "wf-plt-351")]
    assert ext.prs[("COPUR/chief-orchestrator", 402)]["state"] == "closed_superseded"
    assert ext.branches[("COPUR/chief-orchestrator", "feat/plt_351-work")]["archived"] is True
    assert ext.branches[("COPUR/chief-orchestrator", "feat/plt_351-work")]["head_sha"] == "b2c3d4e"
    assert ext.cards["PLT-351"]["status"] == "planned"
    assert "[SUPERSEDED" in ext.comments[("PLT-351", "c-402")]["body"]
    assert ext.dispatch_records["PLT-351"]["state"] == "rewound"
    assert ext.dispatch_records["PLT-351"].get("fake_failed", False) is False
    assert engine.verify_audit_chain() == []


def test_retrying_interrupted_compensation_sequence_is_idempotent_and_workflow_replays_cleanly(
    tmp_path: pathlib.Path,
):
    from temporalio.client import WorkflowHistory
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker
    from orchestrator import config, workflow_reset_saga as wrs

    policy = wrs.WorkflowResetSagaPolicy.from_env(config.workflow_reset_saga_env({}))
    ledger = wrs.SagaLedgerStore(tmp_path / "ledger.json")
    ext = wrs.InMemoryExternalEffectsAdapter()
    temporal_port = wrs.InMemoryTemporalResetAdapter()

    temporal_port.seed_run(
        namespace="fam-plt",
        workflow_id="wf-plt-352",
        run_id="run-403",
        valid_reset_events=(15,),
    )
    ext.seed_branch("COPUR/chief-orchestrator", "feat/plt_352-work", head_sha="c3d4e5f")
    ext.seed_pr("COPUR/chief-orchestrator", 403, branch="feat/plt_352-work", state="open")
    ext.seed_card("PLT-352", status="in-progress", previous_status="planned")
    ext.seed_comment("PLT-352", "c-403", body="Progress note")

    for step_id, kind, target, meta in (
        ("s1-branch", "branch", "b", {"repository": "COPUR/chief-orchestrator", "branch": "feat/plt_352-work"}),
        ("s2-pr", "pull_request", "p", {"repository": "COPUR/chief-orchestrator", "pr_number": 403}),
        ("s3-card", "card_status", "k", {"card_key": "PLT-352", "restore_status": "planned"}),
        ("s4-comment", "comment", "c", {"card_key": "PLT-352", "comment_id": "c-403"}),
    ):
        ledger.register_side_effect(
            run_id="run-403",
            step_id=step_id,
            after_event_id=15,
            kind=kind,
            target=target,
            metadata=meta,
        )

    # Inject transient timeout on pull_request compensation on attempt 1 so comment & card_status succeed first
    ext.fail_once_on_kind = "pull_request"

    engine = wrs.WorkflowResetSagaEngine(
        policy=policy,
        ledger=ledger,
        external=ext,
        temporal_reset=temporal_port,
        audit_log_path=tmp_path / "audit.jsonl",
    )

    req403 = wrs.WorkflowResetRequest(
        reset_request_id="req-403",
        operator_role="engineering-lead",
        namespace="fam-plt",
        workflow_id="wf-plt-352",
        run_id="run-403",
        card_key="PLT-352",
        target_event_id=15,
        reason="recover interrupted reset",
        dry_run=False,
    )

    # First direct attempt aborts mid-compensation BEFORE Temporal reset
    attempt1 = engine.execute_reset(req403)
    assert attempt1.ok is False
    assert temporal_port.reset_calls == []
    assert ext.execution_trace == ["comment:c-403", "card_status:PLT-352"]

    # Retry under the same reset_request_id inside Temporal time-skipping WorkflowEnvironment + Replayer verification!
    async def _run_and_replay():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            acts = wrs.WorkflowResetSagaActivities(engine)
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[wrs.WorkflowResetSagaWorkflow],
                activities=[acts.execute_workflow_reset_saga],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                handle = await env.client.start_workflow(
                    wrs.WorkflowResetSagaWorkflow.run,
                    req403.to_dict(),
                    id=policy.workflow_id_pattern,
                    task_queue="chief-plt",
                )
                out = await asyncio.wait_for(handle.result(), timeout=30.0)
                hist = await handle.fetch_history()

        reloaded = WorkflowHistory.from_json(policy.workflow_id_pattern, hist.to_json_dict())
        rep = await Replayer(
            workflows=[wrs.WorkflowResetSagaWorkflow],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ).replay_workflow(reloaded, raise_on_replay_failure=False)
        assert rep.replay_failure is None
        return out

    retry_out = asyncio.run(_run_and_replay())
    assert retry_out["ok"] is True
    # Completed comment & card_status were NOT re-executed; only remaining pull_request & branch ran!
    assert ext.execution_trace == [
        "comment:c-403",
        "card_status:PLT-352",
        "pull_request:403",
        "branch:feat/plt_352-work",
    ]
    assert len(temporal_port.reset_calls) == 1


def test_invalid_reset_event_unauthorized_role_disabled_policy_tampered_audit_and_markdown_fail_closed(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, workflow_reset_saga as wrs

    policy = wrs.WorkflowResetSagaPolicy.from_env(config.workflow_reset_saga_env({}))
    ledger = wrs.SagaLedgerStore(tmp_path / "ledger.json")
    ext = wrs.InMemoryExternalEffectsAdapter()
    temporal_port = wrs.InMemoryTemporalResetAdapter()
    temporal_port.seed_run(
        namespace="fam-plt",
        workflow_id="wf-plt-353",
        run_id="run-404",
        valid_reset_events=(8, 16),
    )

    audit_path = tmp_path / "audit.jsonl"
    engine = wrs.WorkflowResetSagaEngine(
        policy=policy,
        ledger=ledger,
        external=ext,
        temporal_reset=temporal_port,
        audit_log_path=audit_path,
    )

    # Scenario 4: Invalid reset event 99 fails closed before resetting Temporal and writes rejected audit entry
    synthetic_secret = "ghp_" + "ResetAuditSecretStub12"
    bad_ev = engine.execute_reset(
        wrs.WorkflowResetRequest(
            reset_request_id="req-404",
            operator_role="owner",
            namespace="fam-plt",
            workflow_id="wf-plt-353",
            run_id="run-404",
            card_key="PLT-353",
            target_event_id=99,
            reason=f"operator request token={synthetic_secret}",
            dry_run=False,
        )
    )
    assert bad_ev.ok is False
    assert any("INVALID_RESET_EVENT:99" in v for v in bad_ev.violations)
    assert temporal_port.reset_calls == []
    audit_raw = audit_path.read_text(encoding="utf-8")
    assert "reset_rejected" in audit_raw
    assert synthetic_secret not in audit_raw
    assert engine.verify_audit_chain() == []

    # Unauthorized operator role fails closed
    unauth = engine.execute_reset(
        wrs.WorkflowResetRequest(
            reset_request_id="req-405",
            operator_role="viewer",
            namespace="fam-plt",
            workflow_id="wf-plt-353",
            run_id="run-404",
            card_key="PLT-353",
            target_event_id=16,
            reason="unauthorized attempt",
            dry_run=False,
        )
    )
    assert unauth.ok is False and any("UNAUTHORIZED_OPERATOR_ROLE" in v for v in unauth.violations)

    # Disabled policy fails closed
    dis_engine = wrs.WorkflowResetSagaEngine(
        policy=wrs.WorkflowResetSagaPolicy.from_env(
            config.workflow_reset_saga_env({"CHIEF_WF_RESET_ENABLED": "false"})
        ),
        ledger=ledger,
        external=ext,
        temporal_reset=temporal_port,
        audit_log_path=tmp_path / "audit_dis.jsonl",
    )
    dis_res = dis_engine.execute_reset(
        wrs.WorkflowResetRequest(
            reset_request_id="req-406",
            operator_role="owner",
            namespace="fam-plt",
            workflow_id="wf-plt-353",
            run_id="run-404",
            card_key="PLT-353",
            target_event_id=16,
            reason="disabled check",
            dry_run=True,
        )
    )
    assert dis_res.ok is False and "WF_RESET_DISABLED_FAIL_CLOSED" in dis_res.violations

    # Tampered audit chain detected
    bad_audit = tmp_path / "tampered.jsonl"
    bad_audit.write_text(
        json.dumps({"action": "forged", "prev_hash": "0" * 64, "entry_hash": "bad"}) + "\n",
        encoding="utf-8",
    )
    bad_eng = wrs.WorkflowResetSagaEngine(
        policy=policy,
        ledger=ledger,
        external=ext,
        temporal_reset=temporal_port,
        audit_log_path=bad_audit,
    )
    assert any("AUDIT_ENTRY_HASH_MISMATCH" in e for e in bad_eng.verify_audit_chain())

    # Canonical adoption dossier completeness & strict anonymity
    assert DOC_PATH.is_file(), f"missing canonical PLT-214 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert wrs.validate_workflow_reset_markdown(doc_text) == []
    assert wrs.validate_workflow_reset_markdown("# Incomplete\n") != []
    assert any("anonymity" in e for e in wrs.validate_workflow_reset_markdown(doc_text + "\nleak@gmail.com\n"))
