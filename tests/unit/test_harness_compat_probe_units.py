"""Red-first TDD unit & Temporal time-skipping journey tests for PLT-238:
Harness compatibility probe on the acceptance server.

Trace: PLT-238 / UC-PLT-121 / PLT-FS-72 / PLT-F171 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-238
Gherkin: features/backlog/plt_238.feature & tests/acceptance/features/plt/181_harness_compat_probe.feature
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_238.feature"
PLT_FEATURE = ROOT / "tests" / "acceptance" / "features" / "plt" / "181_harness_compat_probe.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-238-harness-compat-probe.md"


def test_plt_238_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@PLT-238", "@UC-PLT-121", "@PLT-FS-72", "@PLT-F171", "@mvp-1", "@regression"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "Pinned probe session starts and reads AgentEvents on acceptance server 1.32.2" in scenarios
        assert "Probe records kit worker memory and workflow history events per session" in scenarios
        assert "Probe fails closed when targeted at the live Temporal server" in scenarios
        assert "Probe rejects execution if a provider API key or model extra is present" in scenarios
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_harness_compat_probe_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.harness_compat_probe_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-238"
    assert defaults["target_role"] == "acceptance"
    assert defaults["namespace"] == "fam-den"
    assert defaults["server_version"] == "1.32.2"
    assert defaults["kit_version"] == "0.17.0"
    assert defaults["sdk_version"] == "1.37.0"
    assert defaults["workflow_id_prefix"] == "shadow-harness-probe-"
    assert defaults["timeout_seconds"] == 20
    assert defaults["detected_provider_key_names"] == []

    over = config.harness_compat_probe_env(
        {
            "CHIEF_HARNESS_PROBE_ENABLED": "false",
            "CHIEF_HARNESS_PROBE_TARGET_ROLE": "live",
            "CHIEF_HARNESS_PROBE_TIMEOUT_S": "35",
            "OPENAI_API_KEY": "sk-" + "SyntheticKeyNeverEchoed1234",
        }
    )
    assert over["enabled"] is False
    assert over["target_role"] == "live"
    assert over["timeout_seconds"] == 35
    assert over["detected_provider_key_names"] == ["OPENAI_API_KEY"]

    for bad_env in (
        {"CHIEF_HARNESS_PROBE_ENABLED": "maybe"},
        {"CHIEF_HARNESS_PROBE_TARGET_ROLE": "staging"},
        {"CHIEF_HARNESS_PROBE_TIMEOUT_S": "0"},
        {"CHIEF_HARNESS_PROBE_TIMEOUT_S": "abc"},
        {"CHIEF_HARNESS_PROBE_NAMESPACE": "BAD NAMESPACE!"},
    ):
        with pytest.raises(config.ConfigError):
            config.harness_compat_probe_env(bad_env)


def test_pinned_probe_session_runs_on_acceptance_reads_signal_agent_events_records_telemetry_and_is_idempotent(
    tmp_path: pathlib.Path,
):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import config, harness_compat_probe as hcp

    policy = hcp.HarnessProbePolicy.from_env(config.harness_compat_probe_env({}))
    report_path = tmp_path / "probe-reports.json"
    audit_path = tmp_path / "probe-audit.jsonl"
    runner = hcp.HarnessCompatProbeRunner(
        policy=policy,
        report_store_path=report_path,
        audit_log_path=audit_path,
    )

    events_batch = [
        {"seq": 1, "event_type": "session_started", "role": "probe-worker", "summary": "init no-model turn"},
        {"seq": 2, "event_type": "tool_output", "role": "probe-worker", "summary": "signal batch emitted"},
        {"seq": 3, "event_type": "turn_completed", "role": "probe-worker", "summary": "zero model calls"},
    ]

    async def _run_probe_twice():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="chief-den",
                workflows=[hcp.HarnessCompatProbeWorkflow],
            ):
                first = await asyncio.wait_for(
                    runner.run_probe_session(
                        client=env.client,
                        task_queue="chief-den",
                        run_id="1",
                        events_batch=events_batch,
                        installed_packages=("temporalio==1.37.0", "temporal-agent-kit==0.17.0"),
                    ),
                    timeout=30.0,
                )
                second = await asyncio.wait_for(
                    runner.run_probe_session(
                        client=env.client,
                        task_queue="chief-den",
                        run_id="1",
                        events_batch=events_batch,
                        installed_packages=("temporalio==1.37.0", "temporal-agent-kit==0.17.0"),
                    ),
                    timeout=30.0,
                )
                return first, second

    first, second = asyncio.run(_run_probe_twice())
    assert first.ok is True, f"probe failed: {first.violations}"
    assert first.workflow_id == "shadow-harness-probe-1"
    assert first.namespace == "fam-den"
    assert first.server_version == "1.32.2"
    assert first.kit_version == "0.17.0"
    assert first.sdk_version == "1.37.0"
    assert first.server_supports_kit is True
    assert first.model_calls == 0
    assert first.workflows_started == 1
    assert [e["seq"] for e in first.agent_events] == [1, 2, 3]
    assert first.worker_rss_mib > 0.0
    assert first.history_event_count >= 3
    assert first.history_bytes > 0
    assert first.duplicate is False

    # Idempotent replay for same run_id does not duplicate stored record or start another workflow
    assert second.ok is True
    assert second.duplicate is True
    assert second.workflows_started == 0
    saved = json.loads(report_path.read_text(encoding="utf-8"))
    assert list(saved.keys()) == ["shadow-harness-probe-1"]
    assert runner.verify_audit_chain() == []


def test_probe_fails_closed_on_live_server_provider_key_model_extra_version_mismatch_and_dossier(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, harness_compat_probe as hcp

    # 1. Live Temporal server target aborts before connecting and starts 0 workflows
    live_policy = hcp.HarnessProbePolicy.from_env(
        config.harness_compat_probe_env({"CHIEF_HARNESS_PROBE_TARGET_ROLE": "live"})
    )
    runner_live = hcp.HarnessCompatProbeRunner(
        policy=live_policy,
        report_store_path=tmp_path / "live-reports.json",
        audit_log_path=tmp_path / "live-audit.jsonl",
    )
    res_live = asyncio.run(
        runner_live.run_probe_session(
            client=None,
            task_queue="chief-den",
            run_id="2",
            events_batch=[{"seq": 1, "event_type": "turn", "role": "probe", "summary": "blocked"}],
            installed_packages=("temporalio==1.37.0", "temporal-agent-kit==0.17.0"),
        )
    )
    assert res_live.ok is False
    assert res_live.workflows_started == 0
    assert any("LIVE_TARGET_FORBIDDEN" in v for v in res_live.violations)
    assert not (tmp_path / "live-reports.json").exists()

    # 2. Same address as live Temporal server also aborts before connecting
    same_addr_policy = hcp.HarnessProbePolicy.from_env(
        config.harness_compat_probe_env(
            {
                "CHIEF_HARNESS_PROBE_TARGET_ROLE": "acceptance",
                "CHIEF_HARNESS_PROBE_TARGET_ADDRESS": "live-temporal:7233",
                "CHIEF_HARNESS_PROBE_LIVE_ADDRESS": "live-temporal:7233",
            }
        )
    )
    pf_addr = hcp.validate_probe_preflight(
        same_addr_policy,
        installed_packages=("temporalio==1.37.0", "temporal-agent-kit==0.17.0"),
    )
    assert pf_addr.ok is False
    assert any("LIVE_TARGET_FORBIDDEN" in v for v in pf_addr.violations)

    # 3. Provider API key present in environment -> fails closed without echoing key value
    key_policy = hcp.HarnessProbePolicy.from_env(
        config.harness_compat_probe_env({"ANTHROPIC_API_KEY": "sk-" + "ShouldNeverAppear999"})
    )
    pf_key = hcp.validate_probe_preflight(
        key_policy,
        installed_packages=("temporalio==1.37.0", "temporal-agent-kit==0.17.0"),
    )
    assert pf_key.ok is False
    assert any("PROVIDER_API_KEY_FORBIDDEN:ANTHROPIC_API_KEY" in v for v in pf_key.violations)
    assert all("ShouldNeverAppear999" not in v for v in pf_key.violations)

    # 4. Model extra package present -> fails closed
    clean_policy = hcp.HarnessProbePolicy.from_env(config.harness_compat_probe_env({}))
    pf_extra = hcp.validate_probe_preflight(
        clean_policy,
        installed_packages=("temporalio==1.37.0", "temporal-agent-kit==0.17.0", "openai==1.50.0"),
    )
    assert pf_extra.ok is False
    assert any("MODEL_EXTRA_FORBIDDEN" in v for v in pf_extra.violations)

    # 5. Wrong pinned kit/SDK version or disabled policy fails closed
    pf_pin = hcp.validate_probe_preflight(
        clean_policy,
        installed_packages=("temporalio==1.30.0", "temporal-agent-kit==0.16.0"),
    )
    assert pf_pin.ok is False
    assert any("PINNED_VERSION_MISMATCH" in v for v in pf_pin.violations)

    dis_policy = hcp.HarnessProbePolicy.from_env(
        config.harness_compat_probe_env({"CHIEF_HARNESS_PROBE_ENABLED": "false"})
    )
    pf_dis = hcp.validate_probe_preflight(
        dis_policy,
        installed_packages=("temporalio==1.37.0", "temporal-agent-kit==0.17.0"),
    )
    assert pf_dis.ok is False
    assert "PROBE_DISABLED" in pf_dis.violations

    # 6. Canonical dossier completeness & strict anonymity
    assert DOC_PATH.is_file(), f"missing canonical PLT-238 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert hcp.validate_probe_dossier_markdown(doc_text) == []
    assert hcp.validate_probe_dossier_markdown("# Incomplete\n") != []
    assert any(
        "anonymity" in err
        for err in hcp.validate_probe_dossier_markdown(doc_text + "\nEmail: leak@gmail.com\n")
    )
