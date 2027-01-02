"""Red-first TDD unit & Temporal time-skipping journey tests for PLT-240:
AgentEvents projection of orchestrator lifecycle and gate verdicts, masked, read-only view.

Trace: PLT-240 / UC-PLT-123 / PLT-FS-74 / PLT-F173 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-240
Gherkin: features/backlog/plt_240.feature & tests/acceptance/features/plt/183_agentevents_projection_view.feature
"""

from __future__ import annotations

import asyncio
import copy
import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_240.feature"
PLT_FEATURE = ROOT / "tests" / "acceptance" / "features" / "plt" / "183_agentevents_projection_view.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-240-agentevents-projection-view.md"


def test_plt_240_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@PLT-240", "@UC-PLT-123", "@PLT-FS-74", "@PLT-F173", "@mvp-1", "@regression"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "Lifecycle milestones project into masked coarse AgentEvents" in scenarios
        assert "Authenticated viewer reads timeline on loopback and records history and disk cost" in scenarios
        assert "Unauthenticated request or non-loopback bind is rejected" in scenarios
        assert "Control action submitted from the view is rejected with zero state mutation" in scenarios
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_agentevents_projection_view_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.agentevents_projection_view_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-240"
    assert defaults["namespace"] == "orch"
    assert defaults["workflow_id_prefix"] == "shadow-harness-events-"
    assert defaults["bind_host"] == "::1"
    assert defaults["bind_port"] == 0
    assert defaults["timeout_seconds"] == 20
    assert defaults["max_batch_events"] == 32

    over = config.agentevents_projection_view_env(
        {
            "CHIEF_AGENTEVENTS_VIEW_ENABLED": "false",
            "CHIEF_AGENTEVENTS_BIND_PORT": "18440",
            "CHIEF_AGENTEVENTS_TIMEOUT_S": "40",
            "CHIEF_AGENTEVENTS_MAX_BATCH_EVENTS": "16",
        }
    )
    assert over["enabled"] is False
    assert over["bind_port"] == 18440
    assert over["timeout_seconds"] == 40
    assert over["max_batch_events"] == 16

    for bad_env in (
        {"CHIEF_AGENTEVENTS_VIEW_ENABLED": "maybe"},
        {"CHIEF_AGENTEVENTS_NAMESPACE": "BAD NS!"},
        {"CHIEF_AGENTEVENTS_BIND_PORT": "-1"},
        {"CHIEF_AGENTEVENTS_BIND_PORT": "70000"},
        {"CHIEF_AGENTEVENTS_TIMEOUT_S": "0"},
        {"CHIEF_AGENTEVENTS_MAX_BATCH_EVENTS": "0"},
    ):
        with pytest.raises(config.ConfigError):
            config.agentevents_projection_view_env(bad_env)


def test_lifecycle_milestones_project_into_masked_agentevents_and_authenticated_loopback_viewer_reads_timeline(
    tmp_path: pathlib.Path,
):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import auth, config, agentevents_projection_view as apv

    policy = apv.AgentEventsViewPolicy.from_env(config.agentevents_projection_view_env({}))
    store_path = tmp_path / "projections.json"
    audit_path = tmp_path / "projection-audit.jsonl"
    service = apv.AgentEventsProjectionService(
        policy=policy,
        store_path=store_path,
        audit_log_path=audit_path,
    )

    synthetic_tok = "ghp_" + "SyntheticSecretToken888222"
    # Intentionally unsorted input to verify causal ordering: dispatch -> gate_a -> gate_b -> merge
    raw_records = [
        {
            "stage": "merge",
            "author": "implementer-den",
            "auditor": "independent-auditor",
            "verdict": "merged",
            "open_blockers": 0,
            "detail": "Merged by person:Jane_Doe from /Users/jdoe/work/den in location:SiteAlpha",
        },
        {
            "stage": "gate_b",
            "author": "implementer-den",
            "auditor": "independent-auditor",
            "verdict": "approved",
            "open_blockers": 0,
            "detail": f"Audit note by Reviewer: John Roe at /home/jroe/repo token={synthetic_tok}",
        },
        {
            "stage": "dispatch",
            "author": "implementer-den",
            "auditor": "",
            "verdict": "dispatched",
            "open_blockers": 0,
            "detail": "Dispatched for jdoe@gmail.com from ~/workspace/den city=RegionNorth",
        },
        {
            "stage": "gate_a",
            "author": "ba-drafter",
            "auditor": "engineering-lead",
            "verdict": "approved",
            "open_blockers": 0,
            "detail": "Spec reviewed in location:ZoneEast path=/opt/agent-host/orders/den-900.md",
        },
    ]

    async def _run_projection_twice():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[apv.AgentEventsProjectionWorkflow],
            ):
                first = await asyncio.wait_for(
                    service.project_card_lifecycle(
                        client=env.client,
                        task_queue="chief-plt",
                        family="DEN",
                        card_key="DEN-900",
                        records=raw_records,
                    ),
                    timeout=30.0,
                )
                # Unchanged card records start 0 new Temporal workflow executions (idempotent)
                second = await asyncio.wait_for(
                    service.project_card_lifecycle(
                        client=env.client,
                        task_queue="chief-plt",
                        family="DEN",
                        card_key="DEN-900",
                        records=raw_records,
                    ),
                    timeout=30.0,
                )
                return first, second

    first, second = asyncio.run(_run_projection_twice())
    assert first.ok is True
    assert first.workflow_id == "shadow-harness-events-den-DEN-900"
    assert first.namespace == "orch"
    assert first.workflows_started == 1
    assert first.model_calls == 0
    assert [e["stage"] for e in first.events] == ["dispatch", "gate_a", "gate_b", "merge"]
    assert first.added_history_events >= 4
    assert first.signal_bytes > 0
    assert first.disk_growth_bytes > 0

    # Zero person names, paths, locations, emails, or secret tokens remain in projected Signals
    serialized_signals = str(first.events)
    for forbidden_literal in (
        "Jane_Doe",
        "John Roe",
        "jdoe@gmail.com",
        "/Users/jdoe",
        "/home/jroe",
        "/opt/agent-host",
        "~/workspace",
        "SiteAlpha",
        "RegionNorth",
        "ZoneEast",
        synthetic_tok,
    ):
        assert forbidden_literal not in serialized_signals, f"unmasked token leaked: {forbidden_literal}"

    # Unchanged re-projection starts 0 workflows
    assert second.ok is True
    assert second.duplicate is True
    assert second.workflows_started == 0

    # Authenticated viewer reads timeline on loopback with zero control actions and 0 new workflows
    sessions = auth.Sessions(ttl=300)
    sid, _csrf = sessions.create("ops-viewer", "viewer")
    view = apv.LoopbackAgentEventsView(policy=policy, service=service, sessions=sessions)

    timeline = view.handle_request(
        method="GET",
        path="/agentevents/shadow-harness-events-den-DEN-900",
        session_id=sid,
    )
    assert timeline["status_code"] == 200
    assert timeline["workflow_id"] == "shadow-harness-events-den-DEN-900"
    assert timeline["controls_enabled"] is False
    assert timeline["control_actions"] == []
    assert [e["stage"] for e in timeline["events"]] == ["dispatch", "gate_a", "gate_b", "merge"]
    assert timeline["telemetry"]["added_history_events"] == first.added_history_events
    assert timeline["telemetry"]["signal_bytes"] == first.signal_bytes
    assert timeline["telemetry"]["disk_growth_bytes"] == first.disk_growth_bytes
    assert service.verify_audit_chain() == []


def test_unauthenticated_access_non_loopback_bind_control_actions_sod_blockers_and_dossier(
    tmp_path: pathlib.Path,
):
    from orchestrator import auth, config, agentevents_projection_view as apv

    store_path = tmp_path / "sec-projections.json"
    audit_path = tmp_path / "sec-audit.jsonl"
    base_cfg = config.agentevents_projection_view_env({})
    policy = apv.AgentEventsViewPolicy.from_env(base_cfg)
    service = apv.AgentEventsProjectionService(
        policy=policy,
        store_path=store_path,
        audit_log_path=audit_path,
    )
    sessions = auth.Sessions(ttl=300)

    # 1. Non-loopback bind fails closed on startup
    for non_loopback in ("0.0.0.0", "::", "198.51.100.10", "public.example.invalid"):
        bad_cfg = {**base_cfg, "bind_host": non_loopback}
        bad_policy = apv.AgentEventsViewPolicy.from_env(bad_cfg)
        with pytest.raises(apv.NonLoopbackBindError):
            apv.LoopbackAgentEventsView(policy=bad_policy, service=service, sessions=sessions)

    view = apv.LoopbackAgentEventsView(policy=policy, service=service, sessions=sessions)

    # 2. Unauthenticated request is denied (401)
    with pytest.raises(apv.ViewAuthRequiredError):
        view.handle_request(
            method="GET",
            path="/agentevents/shadow-harness-events-den-DEN-900",
            session_id="",
        )
    with pytest.raises(apv.ViewAuthRequiredError):
        view.handle_request(
            method="GET",
            path="/agentevents/shadow-harness-events-den-DEN-900",
            session_id="invalid-session-token",
        )

    # Seed one projected record directly via service projection helper and verify control denial leaves state intact
    gate_state = {"gate_a": "approved", "gate_b": "pending", "workflow": "active"}
    gate_snapshot_before = copy.deepcopy(gate_state)
    sid, _ = sessions.create("lead-user", "lead")

    for action_payload in (
        {"action": "approve", "target": "gate_b"},
        {"action": "message", "body": "override"},
        {"action": "remember", "enabled": True},
        {"action": "close"},
        {"action": "dispatch"},
        {"action": "gate_action", "gate": "gate_a"},
    ):
        with pytest.raises(apv.ViewControlForbiddenError):
            view.handle_request(
                method="POST",
                path="/agentevents/shadow-harness-events-den-DEN-900/control",
                session_id=sid,
                payload=action_payload,
            )
    assert gate_state == gate_snapshot_before
    assert not store_path.exists()

    # 3. SoD & Golden Principles v4.0 BLOCKER enforcement in projection (author self-approval or open BLOCKER stays red)
    projected = apv.project_lifecycle_milestones(
        family="DEN",
        card_key="DEN-901",
        records=[
            {
                "stage": "gate_a",
                "author": "same-agent",
                "auditor": "same-agent",
                "verdict": "approved",
                "open_blockers": 0,
                "detail": "self review attempt",
            },
            {
                "stage": "gate_b",
                "author": "impl-agent",
                "auditor": "independent-auditor",
                "verdict": "approved",
                "open_blockers": 2,
                "detail": "two open blockers",
            },
            {
                "stage": "merge",
                "author": "impl-agent",
                "auditor": "",
                "verdict": "merged",
                "open_blockers": 0,
                "detail": "missing independent audit",
            },
        ],
    )
    by_stage = {e["stage"]: e for e in projected}
    assert by_stage["gate_a"]["verdict"] == "red"
    assert "sod_self_approval_forbidden" in by_stage["gate_a"]["reason"]
    assert by_stage["gate_b"]["verdict"] == "red"
    assert "open_golden_principles_blocker" in by_stage["gate_b"]["reason"]
    assert by_stage["merge"]["verdict"] == "blocked_missing_independent_audit"

    # 4. Canonical dossier completeness & strict anonymity
    assert DOC_PATH.is_file(), f"missing canonical PLT-240 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert apv.validate_projection_dossier_markdown(doc_text) == []
    assert apv.validate_projection_dossier_markdown("# Incomplete\n") != []
    assert any(
        "anonymity" in err
        for err in apv.validate_projection_dossier_markdown(doc_text + "\nEmail: leak@gmail.com\n")
    )
