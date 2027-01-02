"""Red-first TDD unit & Temporal journey tests for PLT-221:
Economics ledger: CI, agent and inference budgets measured per card.

Trace: PLT-221 / UC-PLT-105 / PLT-FS-56 / PLT-F150 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-221
Gherkin: features/backlog/plt_221.feature & tests/acceptance/features/plt/156_per_card_economics_ledger.feature
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_221.feature"
PLT_FEATURE = ROOT / "tests" / "acceptance" / "features" / "plt" / "156_per_card_economics_ledger.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-221-per-card-economics-ledger.md"


def test_plt_221_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@UC-PLT-105", "@PLT-FS-56", "@PLT-F150", "@mvp-1", "@regression"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_per_card_economics_ledger_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.per_card_economics_ledger_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-221"
    assert defaults["push_cap_per_pr"] == 3
    assert defaults["ci_duration_cap_seconds"] == 1200
    assert defaults["review_rounds_cap"] == 2
    assert defaults["band_token_caps"] == {"S1": 30000, "S2": 60000, "S3": 120000, "S4": 240000}
    assert defaults["comment_marker_prefix"] == "chief-economics-breach"
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/agent-economics/per-card-budget-ledger/mvp-1/record-card-economics/v01/record-dispatch-ledger"
    )

    over = config.per_card_economics_ledger_env(
        {
            "CHIEF_ECON_LEDGER_ENABLED": "false",
            "CHIEF_ECON_PUSH_CAP_PER_PR": "2",
            "CHIEF_ECON_CI_DURATION_CAP_S": "900",
            "CHIEF_ECON_REVIEW_ROUNDS_CAP": "1",
            "CHIEF_ECON_TOKEN_CAP_S2": "50000",
            "CHIEF_ECON_MARKER_PREFIX": "custom-econ-marker",
        }
    )
    assert over["enabled"] is False
    assert over["push_cap_per_pr"] == 2
    assert over["ci_duration_cap_seconds"] == 900
    assert over["review_rounds_cap"] == 1
    assert over["band_token_caps"]["S2"] == 50000
    assert over["comment_marker_prefix"] == "custom-econ-marker"

    for bad_env in (
        {"CHIEF_ECON_LEDGER_ENABLED": "maybe"},
        {"CHIEF_ECON_PUSH_CAP_PER_PR": "0"},
        {"CHIEF_ECON_CI_DURATION_CAP_S": "10"},
        {"CHIEF_ECON_REVIEW_ROUNDS_CAP": "0"},
        {"CHIEF_ECON_TOKEN_CAP_S2": "-5"},
        {"CHIEF_ECON_TOKEN_CAP_S2": "abc"},
        {"CHIEF_ECON_MARKER_PREFIX": "BAD MARKER!"},
        {"CHIEF_ECON_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.per_card_economics_ledger_env(bad_env)


def test_completed_dispatch_records_reported_tokens_and_not_reported_without_fake_estimates_idempotently(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, per_card_economics_ledger as pcel

    policy = pcel.EconomicsLedgerPolicy.from_env(config.per_card_economics_ledger_env({}))
    store = pcel.AppendOnlyEconomicsLedgerStore(tmp_path / "ledger.jsonl")
    kaneo = pcel.InMemoryEconomicsCardAdapter()
    engine = pcel.PerCardEconomicsEngine(
        policy=policy,
        store=store,
        kaneo=kaneo,
        error_log_path=tmp_path / "errors.jsonl",
    )

    # Scenario 1: Reported token usage + first-pass true + idempotency on duplicate dispatch_id
    rec380 = pcel.DispatchEconomicsRecord(
        dispatch_id="disp-380-1",
        card_key="PLT-380",
        role="implementer",
        band="S2",
        model_alias="implementer-tier",
        effort="medium",
        duration_seconds=185,
        attempt_number=1,
        review_rounds=0,
        succeeded=True,
        input_tokens=14000,
        output_tokens=3000,
        cached_tokens=8000,
        ci_runs=1,
        pushes=1,
        ci_duration_seconds=210,
    )
    out1 = engine.record_dispatch(rec380)
    out1_dup = engine.record_dispatch(rec380)  # idempotent duplicate dispatch_id
    assert out1.ok is True and out1.ledger_persisted is True
    assert out1_dup.duplicate_ignored is True

    rollup380 = engine.rollup_card("PLT-380")
    assert rollup380["role"] == "implementer"
    assert rollup380["band"] == "S2"
    assert rollup380["model_alias"] == "implementer-tier"
    assert rollup380["effort"] == "medium"
    assert rollup380["attempts"] == 1
    assert rollup380["review_rounds"] == 0
    assert rollup380["first_pass"] is True
    assert rollup380["ci_runs"] == 1
    assert rollup380["pushes"] == 1
    assert rollup380["token_usage"] == {
        "input": 14000,
        "output": 3000,
        "cached": 8000,
        "total": 17000,
    }

    # Scenario 2: Adapter omits token telemetry -> stored strictly as "not reported", zero fake estimates
    rec381 = pcel.DispatchEconomicsRecord(
        dispatch_id="disp-381-1",
        card_key="PLT-381",
        role="implementer",
        band="S1",
        model_alias="mechanical-tier",
        effort="low",
        duration_seconds=95,
        attempt_number=1,
        review_rounds=0,
        succeeded=True,
        input_tokens=None,
        output_tokens=None,
        cached_tokens=None,
        ci_runs=1,
        pushes=1,
        ci_duration_seconds=120,
    )
    out2 = engine.record_dispatch(rec381)
    assert out2.ok is True
    rollup381 = engine.rollup_card("PLT-381")
    assert rollup381["token_usage"] == "not reported"
    assert rollup381["ci_runs"] == 1
    assert rollup381["pushes"] == 1
    assert store.verify_chain() == []


def test_budget_breach_upserts_one_deduplicated_kaneo_comment_and_appears_in_nightly_temporal_summary(
    tmp_path: pathlib.Path,
):
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker
    from orchestrator import config, per_card_economics_ledger as pcel

    policy = pcel.EconomicsLedgerPolicy.from_env(config.per_card_economics_ledger_env({}))
    store = pcel.AppendOnlyEconomicsLedgerStore(tmp_path / "ledger.jsonl")
    kaneo = pcel.InMemoryEconomicsCardAdapter()
    engine = pcel.PerCardEconomicsEngine(
        policy=policy,
        store=store,
        kaneo=kaneo,
        error_log_path=tmp_path / "errors.jsonl",
    )

    async def _run_temporal_dispatch_and_nightly():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            acts = pcel.PerCardEconomicsActivities(engine)
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[pcel.PerCardEconomicsLedgerWorkflow],
                activities=[
                    acts.record_card_dispatch_economics,
                    acts.build_nightly_economics_report,
                ],
                workflow_runner=UnsandboxedWorkflowRunner(),
            ):
                # Update 1 on PLT-382: 2 pushes, 2 review rounds (within S2 cap: 3 pushes, 2 rounds)
                await asyncio.wait_for(
                    env.client.execute_workflow(
                        pcel.PerCardEconomicsLedgerWorkflow.run,
                        {
                            "operation": "record",
                            "record": pcel.DispatchEconomicsRecord(
                                dispatch_id="disp-382-1",
                                card_key="PLT-382",
                                role="implementer",
                                band="S2",
                                model_alias="implementer-tier",
                                effort="medium",
                                duration_seconds=300,
                                attempt_number=1,
                                review_rounds=2,
                                succeeded=False,
                                input_tokens=20000,
                                output_tokens=5000,
                                cached_tokens=4000,
                                ci_runs=2,
                                pushes=2,
                                ci_duration_seconds=400,
                            ).to_dict(),
                        },
                        id=policy.workflow_id_pattern + "-u1",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                # Update 2 on PLT-382: cumulative pushes reaches 4 (>3) and review round 3 (>2)
                breach1 = await asyncio.wait_for(
                    env.client.execute_workflow(
                        pcel.PerCardEconomicsLedgerWorkflow.run,
                        {
                            "operation": "record",
                            "record": pcel.DispatchEconomicsRecord(
                                dispatch_id="disp-382-2",
                                card_key="PLT-382",
                                role="implementer",
                                band="S2",
                                model_alias="implementer-tier",
                                effort="medium",
                                duration_seconds=250,
                                attempt_number=2,
                                review_rounds=3,
                                succeeded=False,
                                input_tokens=25000,
                                output_tokens=6000,
                                cached_tokens=5000,
                                ci_runs=2,
                                pushes=2,  # cumulative pushes = 4
                                ci_duration_seconds=450,
                            ).to_dict(),
                        },
                        id=policy.workflow_id_pattern + "-u2",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                # Update 3 on PLT-382: another breach update -> updates existing comment in place (still 1 comment!)
                await asyncio.wait_for(
                    env.client.execute_workflow(
                        pcel.PerCardEconomicsLedgerWorkflow.run,
                        {
                            "operation": "record",
                            "record": pcel.DispatchEconomicsRecord(
                                dispatch_id="disp-382-3",
                                card_key="PLT-382",
                                role="implementer",
                                band="S2",
                                model_alias="implementer-tier",
                                effort="medium",
                                duration_seconds=200,
                                attempt_number=3,
                                review_rounds=3,
                                succeeded=True,
                                input_tokens=None,
                                output_tokens=None,
                                cached_tokens=None,
                                ci_runs=1,
                                pushes=1,  # cumulative pushes = 5
                                ci_duration_seconds=300,
                            ).to_dict(),
                        },
                        id=policy.workflow_id_pattern + "-u3",
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                # Scheduled nightly local summary
                summary = await asyncio.wait_for(
                    env.client.execute_workflow(
                        pcel.PerCardEconomicsLedgerWorkflow.run,
                        {"operation": "nightly_summary"},
                        id=policy.workflow_id_pattern,
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )
                return breach1, summary

    breach1_res, nightly = asyncio.run(_run_temporal_dispatch_and_nightly())
    assert len(breach1_res["breaches"]) >= 2
    # Strictly 1 deduplicated breach comment on PLT-382!
    assert len(kaneo.comments["PLT-382"]) == 1
    c_body = kaneo.comments["PLT-382"][0]["body"]
    assert "PUSH_CAP_BREACHED" in c_body
    assert "REVIEW_ROUNDS_CAP_BREACHED" in c_body

    s2_bucket = nightly["by_band_and_role"]["S2:implementer"]
    assert "PLT-382" in s2_bucket["breached_cards"]
    assert s2_bucket["dispatches"] == 3
    assert s2_bucket["not_reported_dispatches"] == 1
    assert s2_bucket["pushes"] == 5


def test_fail_open_storage_fault_never_blocks_dispatch_and_provider_agnostic_and_markdown_checks(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, per_card_economics_ledger as pcel

    policy = pcel.EconomicsLedgerPolicy.from_env(config.per_card_economics_ledger_env({}))

    # Scenario 4: Ledger store unavailable (raises OSError) -> fail-open logs locally and completes dispatch normally!
    broken_store = pcel.AppendOnlyEconomicsLedgerStore(tmp_path / "broken.jsonl", inject_write_failure=True)
    err_log = tmp_path / "observability_errors.jsonl"
    engine_fault = pcel.PerCardEconomicsEngine(
        policy=policy,
        store=broken_store,
        kaneo=pcel.InMemoryEconomicsCardAdapter(),
        error_log_path=err_log,
    )
    res_fault = engine_fault.record_dispatch(
        pcel.DispatchEconomicsRecord(
            dispatch_id="disp-383-1",
            card_key="PLT-383",
            role="implementer",
            band="S2",
            model_alias="implementer-tier",
            effort="medium",
            duration_seconds=140,
            attempt_number=1,
            review_rounds=0,
            succeeded=True,
            input_tokens=10000,
            output_tokens=2000,
            cached_tokens=0,
            ci_runs=1,
            pushes=1,
            ci_duration_seconds=180,
        )
    )
    assert res_fault.ok is True
    assert res_fault.dispatch_completed is True
    assert res_fault.ledger_persisted is False
    assert res_fault.observability_error is not None
    assert err_log.is_file() and "PLT-383" in err_log.read_text(encoding="utf-8")

    # Provider-agnostic gate: hard-coded vendor model names in model_alias are rejected by validator
    assert pcel.validate_provider_agnostic_alias("implementer-tier") == []
    assert pcel.validate_provider_agnostic_alias("vendor-gpt-4o") != []

    # Tampered ledger chain detected
    tampered = tmp_path / "tampered.jsonl"
    tampered.write_text(
        json.dumps({"dispatch_id": "forged", "prev_hash": "0" * 64, "entry_hash": "bad"}) + "\n",
        encoding="utf-8",
    )
    assert any("LEDGER_ENTRY_HASH_MISMATCH" in e for e in pcel.AppendOnlyEconomicsLedgerStore(tampered).verify_chain())

    # Canonical adoption dossier completeness & strict anonymity
    assert DOC_PATH.is_file(), f"missing canonical PLT-221 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert pcel.validate_economics_ledger_markdown(doc_text) == []
    assert pcel.validate_economics_ledger_markdown("# Incomplete\n") != []
    assert any("anonymity" in e for e in pcel.validate_economics_ledger_markdown(doc_text + "\nleak@gmail.com\n"))
