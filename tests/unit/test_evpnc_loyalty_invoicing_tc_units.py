"""Red-first TDD unit & Temporal journey tests for PLT-94:
[TEST-P1-12] EV_PNC_loyalty & EV_PNC_invoicing: Testcontainers Kafka+Postgres integration tests.

Trace: PLT-94 / UC-PLT-52 / PLT-FS-07 / PLT-F66 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-94
Gherkin: features/backlog/plt_94.feature & tests/acceptance/features/plt/66_evpnc_loyalty_invoicing_testcontainers.feature
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_94.feature"
PLT_FEATURE = (
    ROOT / "tests" / "acceptance" / "features" / "plt" / "66_evpnc_loyalty_invoicing_testcontainers.feature"
)
DOC_PATH = ROOT / "docs" / "adoption" / "plt-94-evpnc-loyalty-invoicing-testcontainers.md"


def _green_junit_xml(tests: int = 4, failures: int = 0, skipped: int = 0) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<testsuite name="ContainerIntegrationIT" tests="{tests}" failures="{failures}" errors="0" skipped="{skipped}">\n'
        '  <testcase classname="ContainerIntegrationIT" name="duplicateAndOutOfOrderEventsHandledIdempotently"/>\n'
        "</testsuite>\n"
    )


def test_plt_94_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@UC-PLT-52", "@PLT-FS-07", "@PLT-F66", "@mvp-1", "@regression"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_evpnc_loyalty_invoicing_tc_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.evpnc_loyalty_invoicing_tc_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-94"
    assert defaults["target_java_major"] == 25
    assert defaults["postgres_image"] == "postgres:17-alpine"
    assert defaults["kafka_image"] == "apache/kafka-native:3.9.0"
    assert defaults["await_timeout_seconds"] == 15
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/testcontainers-integration-gate/platform-walking-skeletons/mvp-1/loyalty-invoicing-testcontainers/v01/enforce-container-integration"
    )

    over = config.evpnc_loyalty_invoicing_tc_env(
        {
            "CHIEF_EVPNC_TC_ENABLED": "false",
            "CHIEF_EVPNC_TC_POSTGRES_IMAGE": "postgres:17.2-alpine",
            "CHIEF_EVPNC_TC_KAFKA_IMAGE": "apache/kafka-native:3.9.1",
            "CHIEF_EVPNC_TC_AWAIT_TIMEOUT_S": "30",
        }
    )
    assert over["enabled"] is False
    assert over["postgres_image"] == "postgres:17.2-alpine"
    assert over["kafka_image"] == "apache/kafka-native:3.9.1"
    assert over["await_timeout_seconds"] == 30

    for bad_env in (
        {"CHIEF_EVPNC_TC_ENABLED": "maybe"},
        {"CHIEF_EVPNC_TC_JAVA_MAJOR": "21"},
        {"CHIEF_EVPNC_TC_POSTGRES_IMAGE": "postgres:latest"},
        {"CHIEF_EVPNC_TC_KAFKA_IMAGE": "apache/kafka-native:latest"},
        {"CHIEF_EVPNC_TC_AWAIT_TIMEOUT_S": "0"},
        {"CHIEF_EVPNC_TC_AWAIT_TIMEOUT_S": "abc"},
        {"CHIEF_EVPNC_TC_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.evpnc_loyalty_invoicing_tc_env(bad_env)


def test_loyalty_earn_burn_and_invoicing_outbox_relay_handle_duplicate_and_out_of_order_events_idempotently():
    from orchestrator import evpnc_loyalty_invoicing_tc as elt

    # Scenario 2: EV_PNC_loyalty earn/burn idempotency + out-of-order burn before earn
    loyalty = elt.LoyaltyEarnBurnIdempotencyVerifier()
    # Burn arrives BEFORE paired earn for sess-9 -> staged cleanly without negative balance
    r_burn_early = loyalty.ingest_event(
        elt.LoyaltyEvent(
            event_id="ev-burn-9",
            member_id="mem-101",
            session_id="sess-9",
            kind="BURN",
            points=40,
            sequence=2,
        )
    )
    assert r_burn_early["status"] == "staged_pending_earn"
    assert loyalty.balance("mem-101") == 0

    # Paired earn arrives -> applies earn (+100) AND reconciles staged burn (-40) => balance 60!
    r_earn = loyalty.ingest_event(
        elt.LoyaltyEvent(
            event_id="ev-earn-9",
            member_id="mem-101",
            session_id="sess-9",
            kind="EARN",
            points=100,
            sequence=1,
        )
    )
    assert r_earn["status"] == "applied"
    assert loyalty.balance("mem-101") == 60

    # Duplicate replays of both earn and burn -> 0 extra mutations, balance stays 60!
    assert loyalty.ingest_event(
        elt.LoyaltyEvent("ev-earn-9", "mem-101", "sess-9", "EARN", 100, 1)
    )["duplicate_ignored"] is True
    assert loyalty.ingest_event(
        elt.LoyaltyEvent("ev-burn-9", "mem-101", "sess-9", "BURN", 40, 2)
    )["duplicate_ignored"] is True
    assert loyalty.balance("mem-101") == 60
    assert len(loyalty.ledger_entries("mem-101")) == 2

    # Scenario 3: EV_PNC_invoicing atomic outbox persistence, relay deduplication, and out-of-order version watermark
    invoicing = elt.InvoicingOutboxRelayVerifier()
    # Version 2 (FINALIZED) arrives before stale Version 1 (ISSUED)
    inv_v2 = invoicing.persist_invoice_with_outbox(
        command_id="cmd-201-v2",
        invoice_id="inv-201",
        version=2,
        state="FINALIZED",
        amount_cents=2500,
    )
    assert inv_v2["persisted"] is True
    # Duplicate command_id does not create a second outbox row
    inv_v2_dup = invoicing.persist_invoice_with_outbox(
        command_id="cmd-201-v2",
        invoice_id="inv-201",
        version=2,
        state="FINALIZED",
        amount_cents=2500,
    )
    assert inv_v2_dup["duplicate_ignored"] is True
    assert len(invoicing.outbox_rows) == 1

    # Out-of-order stale version 1 arrives late -> ignored by monotonic version watermark!
    inv_v1_late = invoicing.persist_invoice_with_outbox(
        command_id="cmd-201-v1",
        invoice_id="inv-201",
        version=1,
        state="ISSUED",
        amount_cents=2500,
    )
    assert inv_v1_late["stale_out_of_order_ignored"] is True
    assert invoicing.invoices["inv-201"]["state"] == "FINALIZED"
    assert invoicing.invoices["inv-201"]["version"] == 2

    # Relay publishes pending outbox once; second relay call publishes 0 duplicates; consumer deduplicates redelivery
    relayed_1 = invoicing.relay_pending_outbox()
    relayed_2 = invoicing.relay_pending_outbox()
    assert len(relayed_1) == 1
    assert relayed_2 == ()
    assert invoicing.consume_relayed_message(relayed_1[0])["applied"] is True
    assert invoicing.consume_relayed_message(relayed_1[0])["duplicate_ignored"] is True


def test_rendered_java25_testcontainers_suites_and_temporal_workflow_pass_green_for_both_repos(
    tmp_path: pathlib.Path,
):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker
    from orchestrator import config, evpnc_loyalty_invoicing_tc as elt

    policy = elt.TestcontainersGatePolicy.from_env(config.evpnc_loyalty_invoicing_tc_env({}))
    gradle_cfg = elt.render_gradle_testcontainers_dependencies(policy=policy)
    ci_wf = elt.render_testcontainers_ci_workflow()
    loyalty_it = elt.render_java25_testcontainers_suite("COPUR/EV_PNC_loyalty", policy=policy)
    invoicing_it = elt.render_java25_testcontainers_suite("COPUR/EV_PNC_invoicing", policy=policy)

    snaps = [
        elt.RepoTestcontainersSnapshot(
            repository="COPUR/EV_PNC_loyalty",
            gradle_build_text=gradle_cfg,
            integration_test_source=loyalty_it,
            ci_workflow_text=ci_wf,
            junit_xml_text=_green_junit_xml(tests=4),
        ).to_dict(),
        elt.RepoTestcontainersSnapshot(
            repository="COPUR/EV_PNC_invoicing",
            gradle_build_text=gradle_cfg,
            integration_test_source=invoicing_it,
            ci_workflow_text=ci_wf,
            junit_xml_text=_green_junit_xml(tests=4),
        ).to_dict(),
    ]

    async def _run_wf():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            acts = elt.EvPncTestcontainersActivities(
                policy=policy,
                audit_log_path=tmp_path / "audit.jsonl",
            )
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[elt.EvPncLoyaltyInvoicingTcWorkflow],
                activities=[acts.evaluate_loyalty_invoicing_testcontainers],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                return await asyncio.wait_for(
                    env.client.execute_workflow(
                        elt.EvPncLoyaltyInvoicingTcWorkflow.run,
                        {"snapshots": snaps},
                        id=policy.workflow_id_pattern,
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )

    wf_out = asyncio.run(_run_wf())
    assert wf_out["ok"] is True
    assert wf_out["evaluated_count"] == 2
    assert wf_out["violations"] == []
    assert elt.verify_tc_audit_chain(tmp_path / "audit.jsonl") == []


def test_negative_fail_closed_h2_substitute_thread_sleep_missing_containers_failed_junit_and_markdown(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, evpnc_loyalty_invoicing_tc as elt

    disabled = elt.TestcontainersGatePolicy.from_env(
        config.evpnc_loyalty_invoicing_tc_env({"CHIEF_EVPNC_TC_ENABLED": "false"})
    )
    res_dis = elt.evaluate_loyalty_invoicing_fleet(
        policy=disabled,
        snapshots=(),
        audit_log_path=tmp_path / "dis.jsonl",
    )
    assert res_dis.ok is False and "EVPNC_TC_DISABLED_FAIL_CLOSED" in res_dis.violations

    policy = elt.TestcontainersGatePolicy.from_env(config.evpnc_loyalty_invoicing_tc_env({}))
    bad_snap = elt.RepoTestcontainersSnapshot(
        repository="COPUR/EV_PNC_loyalty",
        gradle_build_text="dependencies { testImplementation 'com.h2database:h2:2.2.224' }\n",
        integration_test_source="class BadIT { void t() throws Exception { Thread.sleep(5000); } }\n",
        ci_workflow_text="jobs:\n  it:\n    runs-on: ubuntu-24.04\n    continue-on-error: true\n",
        junit_xml_text=_green_junit_xml(tests=2, failures=1, skipped=1),
    )
    bad_ev = elt.evaluate_repo_testcontainers_gate(policy=policy, snapshot=bad_snap)
    assert bad_ev.ok is False
    assert any("IN_MEMORY_SUBSTITUTE_FORBIDDEN" in v for v in bad_ev.violations)
    assert any("FLAKY_THREAD_SLEEP_FORBIDDEN" in v for v in bad_ev.violations)
    assert any("MISSING_TESTCONTAINERS_POSTGRES" in v for v in bad_ev.violations)
    assert any("MISSING_TESTCONTAINERS_KAFKA" in v for v in bad_ev.violations)
    assert any("MISSING_DUPLICATE_IDEMPOTENCY_TEST" in v for v in bad_ev.violations)
    assert any("MISSING_OUT_OF_ORDER_TEST" in v for v in bad_ev.violations)
    assert any("INTEGRATION_TEST_FAILED_OR_SKIPPED" in v for v in bad_ev.violations)

    # Tampered audit chain detected
    bad_audit = tmp_path / "bad_audit.jsonl"
    bad_audit.write_text(
        json.dumps({"action": "forged", "prev_hash": "0" * 64, "entry_hash": "bad"}) + "\n",
        encoding="utf-8",
    )
    assert any("AUDIT_ENTRY_HASH_MISMATCH" in e for e in elt.verify_tc_audit_chain(bad_audit))

    # Canonical adoption dossier completeness & strict anonymity
    assert DOC_PATH.is_file(), f"missing canonical PLT-94 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert elt.validate_loyalty_invoicing_tc_markdown(doc_text) == []
    assert elt.validate_loyalty_invoicing_tc_markdown("# Incomplete\n") != []
    assert any("anonymity" in e for e in elt.validate_loyalty_invoicing_tc_markdown(doc_text + "\nleak@gmail.com\n"))
