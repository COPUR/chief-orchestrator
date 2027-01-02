"""Red-first TDD unit & Temporal Replayer journey tests for PLT-213:
Replay tests against recorded histories in CI.

Trace: PLT-213 / UC-PLT-97 / PLT-FS-48 / PLT-F142 / UC-PLT-BACKLOG / PLT-FS-BACKLOG / PLT-F-213
Gherkin: features/backlog/plt_213.feature & tests/acceptance/features/plt/148_workflow_history_replay.feature
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import json
import pathlib
import pytest
from temporalio import activity, workflow

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKLOG_FEATURE = ROOT / "features" / "backlog" / "plt_213.feature"
PLT_FEATURE = ROOT / "tests" / "acceptance" / "features" / "plt" / "148_workflow_history_replay.feature"
DOC_PATH = ROOT / "docs" / "adoption" / "plt-213-workflow-history-replay.md"
COMMITTED_CORPUS_DIR = ROOT / "regression" / "workflow_histories"


@activity.defn(name="check-status")
async def _act_check_status(payload: dict) -> dict:
    return {"status": "ready", "card": payload.get("card", "PLT-1")}


@activity.defn(name="dispatch-order")
async def _act_dispatch_order(payload: dict) -> dict:
    return {"dispatched": True, "card": payload.get("card", "PLT-1")}


@workflow.defn(name="ChiefFamilyWorkflow", sandboxed=False)
class _ChiefFamilyWorkflowV1:
    @workflow.run
    async def run(self, payload: dict) -> dict:
        st = await workflow.execute_activity(
            "check-status",
            payload,
            start_to_close_timeout=datetime.timedelta(seconds=10),
        )
        return await workflow.execute_activity(
            "dispatch-order",
            {"card": st["card"]},
            start_to_close_timeout=datetime.timedelta(seconds=10),
        )


@workflow.defn(name="ChiefFamilyWorkflow", sandboxed=False)
class _ChiefFamilyWorkflowPatchedV2:
    @workflow.run
    async def run(self, payload: dict) -> dict:
        if workflow.patched("plt-213-reorder-v2"):
            d = await workflow.execute_activity(
                "dispatch-order",
                payload,
                start_to_close_timeout=datetime.timedelta(seconds=10),
            )
            return await workflow.execute_activity(
                "check-status",
                d,
                start_to_close_timeout=datetime.timedelta(seconds=10),
            )
        st = await workflow.execute_activity(
            "check-status",
            payload,
            start_to_close_timeout=datetime.timedelta(seconds=10),
        )
        return await workflow.execute_activity(
            "dispatch-order",
            {"card": st["card"]},
            start_to_close_timeout=datetime.timedelta(seconds=10),
        )


@workflow.defn(name="ChiefFamilyWorkflow", sandboxed=False)
class _ChiefFamilyWorkflowBrokenUnpatched:
    @workflow.run
    async def run(self, payload: dict) -> dict:
        # Unpatched reordering of check-status and dispatch-order -> NondeterminismError!
        d = await workflow.execute_activity(
            "dispatch-order",
            payload,
            start_to_close_timeout=datetime.timedelta(seconds=10),
        )
        return await workflow.execute_activity(
            "check-status",
            d,
            start_to_close_timeout=datetime.timedelta(seconds=10),
        )


def test_plt_213_gherkin_features_parse_without_boilerplate():
    from gherkin.parser import Parser

    for feat_path in (BACKLOG_FEATURE, PLT_FEATURE):
        assert feat_path.is_file(), f"missing Gherkin spec: {feat_path}"
        raw = feat_path.read_text(encoding="utf-8")
        doc = Parser().parse(raw)
        feat = doc["feature"]
        tags = {t["name"] for t in feat["tags"]}
        assert {"@UC-PLT-97", "@PLT-FS-48", "@PLT-F142", "@mvp-1"} <= tags
        scenarios = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
        assert len(scenarios) == 4
        assert "is implemented as described" not in raw
        assert "handles that input" not in raw


def test_single_loader_workflow_history_replay_env_defaults_overrides_and_fail_closed():
    from orchestrator import config

    defaults = config.workflow_history_replay_env({})
    assert defaults["enabled"] is True
    assert defaults["card_id"] == "PLT-213"
    assert defaults["corpus_dir"] == "regression/workflow_histories"
    assert defaults["replay_timeout_seconds"] == 25
    assert defaults["require_full_inventory"] is True
    assert (
        defaults["workflow_id_pattern"]
        == "/plt/workflow-determinism-assurance/recorded-history-replay/mvp-1/replay-recorded-histories/v01/run-history-replayer"
    )

    over = config.workflow_history_replay_env(
        {
            "CHIEF_HISTORY_REPLAY_ENABLED": "false",
            "CHIEF_HISTORY_REPLAY_CORPUS_DIR": "var/test_histories",
            "CHIEF_HISTORY_REPLAY_TIMEOUT_S": "15",
            "CHIEF_HISTORY_REPLAY_REQUIRE_FULL_INVENTORY": "false",
        }
    )
    assert over["enabled"] is False
    assert over["corpus_dir"] == "var/test_histories"
    assert over["replay_timeout_seconds"] == 15
    assert over["require_full_inventory"] is False

    for bad_env in (
        {"CHIEF_HISTORY_REPLAY_ENABLED": "maybe"},
        {"CHIEF_HISTORY_REPLAY_CORPUS_DIR": "../escape"},
        {"CHIEF_HISTORY_REPLAY_CORPUS_DIR": "/abs/path"},
        {"CHIEF_HISTORY_REPLAY_TIMEOUT_S": "0"},
        {"CHIEF_HISTORY_REPLAY_TIMEOUT_S": "abc"},
        {"CHIEF_HISTORY_REPLAY_REQUIRE_FULL_INVENTORY": "invalid"},
        {"CHIEF_HISTORY_REPLAY_WORKFLOW_ID": "/too/short"},
    ):
        with pytest.raises(config.ConfigError):
            config.workflow_history_replay_env(bad_env)


def test_capture_masks_payload_secrets_and_replayer_passes_clean_and_patched_but_catches_unpatched_reorder(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, workflow_history_replay as whr

    policy = whr.HistoryReplayPolicy.from_env(config.workflow_history_replay_env({}))
    corpus_dir = tmp_path / "corpus"

    synthetic_secret = "sk-" + "LiveCredentialStub9999"
    fixture = asyncio.run(
        whr.capture_workflow_history_fixture(
            fixture_id="chief-family-v1",
            workflow_cls=_ChiefFamilyWorkflowV1,
            workflow_arg={"card": "PLT-213", "api_key": synthetic_secret},
            activities=(_act_check_status, _act_dispatch_order),
            version_tag="v1",
            active_patches=(),
            namespace="fam-plt",
        )
    )
    whr.write_history_fixture(corpus_dir / "chief-family-v1.json", fixture)

    # Scenario 4: sensitive payload values & host identity are masked, hygiene check is 100% clean
    raw_file = (corpus_dir / "chief-family-v1.json").read_text(encoding="utf-8")
    assert synthetic_secret not in raw_file
    assert base64.b64encode(synthetic_secret.encode("utf-8")).decode("ascii") not in raw_file
    assert whr.validate_history_fixture_hygiene(fixture) == []

    # Injecting an unmasked credential inside base64 payload data fails closed!
    dirty_fixture = json.loads(raw_file)
    dirty_b64 = base64.b64encode(json.dumps({"api_key": synthetic_secret}).encode("utf-8")).decode("ascii")
    dirty_fixture["history"]["events"][0]["workflowExecutionStartedEventAttributes"]["input"]["payloads"][0]["data"] = (
        dirty_b64
    )
    hygiene_errs = whr.validate_history_fixture_hygiene(dirty_fixture)
    assert any("SECRET_HYGIENE_VIOLATION" in e for e in hygiene_errs)

    # Scenario 1: Offline in-memory Replayer replays v1 cleanly against both V1 and PatchedV2!
    rep_v1 = asyncio.run(
        whr.replay_history_corpus(
            corpus_dir=corpus_dir,
            workflows=(_ChiefFamilyWorkflowV1,),
            policy=policy,
            expected_workflows=("ChiefFamilyWorkflow",),
        )
    )
    assert rep_v1.ok is True
    assert rep_v1.replayed_count == 1
    assert rep_v1.failures == ()

    rep_patched = asyncio.run(
        whr.replay_history_corpus(
            corpus_dir=corpus_dir,
            workflows=(_ChiefFamilyWorkflowPatchedV2,),
            policy=policy,
            expected_workflows=("ChiefFamilyWorkflow",),
        )
    )
    assert rep_patched.ok is True
    assert rep_patched.replayed_count == 1

    # Scenario 2: Unpatched reordering fails CI Replayer naming ChiefFamilyWorkflow, version_tag, and event_id!
    rep_broken = asyncio.run(
        whr.replay_history_corpus(
            corpus_dir=corpus_dir,
            workflows=(_ChiefFamilyWorkflowBrokenUnpatched,),
            policy=policy,
            expected_workflows=("ChiefFamilyWorkflow",),
        )
    )
    assert rep_broken.ok is False
    assert len(rep_broken.failures) == 1
    fail = rep_broken.failures[0]
    assert fail["workflow_name"] == "ChiefFamilyWorkflow"
    assert fail["version_tag"] == "v1"
    assert fail["event_id"] != "" and fail["event_id"].isdigit()


def test_history_refresh_preserves_old_fixtures_with_open_runs_and_appends_new_patched_version(
    tmp_path: pathlib.Path,
):
    from orchestrator import workflow_history_replay as whr

    corpus_dir = tmp_path / "corpus"
    fx_v1 = asyncio.run(
        whr.capture_workflow_history_fixture(
            fixture_id="chief-family-v1",
            workflow_cls=_ChiefFamilyWorkflowV1,
            workflow_arg={"card": "PLT-213"},
            activities=(_act_check_status, _act_dispatch_order),
            version_tag="v1",
            active_patches=(),
            namespace="fam-plt",
        )
    )
    fx_v2 = asyncio.run(
        whr.capture_workflow_history_fixture(
            fixture_id="chief-family-v2",
            workflow_cls=_ChiefFamilyWorkflowPatchedV2,
            workflow_arg={"card": "PLT-213"},
            activities=(_act_check_status, _act_dispatch_order),
            version_tag="v2",
            active_patches=("plt-213-reorder-v2",),
            namespace="fam-plt",
        )
    )
    whr.write_history_fixture(corpus_dir / "chief-family-v1.json", fx_v1)
    original_v1_bytes = (corpus_dir / "chief-family-v1.json").read_bytes()

    # Scenario 3: Attempting to delete or overwrite chief-family-v1 while open runs > 0 fails closed!
    res_drop = whr.refresh_history_corpus(
        corpus_dir=corpus_dir,
        additions={"chief-family-v2": fx_v2},
        deletions=("chief-family-v1",),
        open_runs_lookup=lambda ns, ver: 3 if (ns, ver) == ("fam-plt", "v1") else 0,
        audit_log_path=tmp_path / "audit.jsonl",
    )
    assert res_drop.ok is False
    assert any("RETENTION_OPEN_RUNS_PROTECTED:chief-family-v1" in v for v in res_drop.violations)
    assert (corpus_dir / "chief-family-v1.json").read_bytes() == original_v1_bytes

    res_overwrite = whr.refresh_history_corpus(
        corpus_dir=corpus_dir,
        additions={"chief-family-v1": fx_v2},
        deletions=(),
        open_runs_lookup=lambda ns, ver: 2 if (ns, ver) == ("fam-plt", "v1") else 0,
        audit_log_path=tmp_path / "audit.jsonl",
    )
    assert res_overwrite.ok is False
    assert any("RETENTION_OPEN_RUNS_PROTECTED:chief-family-v1" in v for v in res_overwrite.violations)
    assert (corpus_dir / "chief-family-v1.json").read_bytes() == original_v1_bytes

    # Appending chief-family-v2 alongside chief-family-v1 succeeds cleanly!
    res_append = whr.refresh_history_corpus(
        corpus_dir=corpus_dir,
        additions={"chief-family-v2": fx_v2},
        deletions=(),
        open_runs_lookup=lambda ns, ver: 2 if (ns, ver) == ("fam-plt", "v1") else 0,
        audit_log_path=tmp_path / "audit.jsonl",
    )
    assert res_append.ok is True
    assert (corpus_dir / "chief-family-v1.json").is_file()
    assert (corpus_dir / "chief-family-v2.json").is_file()
    assert whr.verify_replay_audit_chain(tmp_path / "audit.jsonl") == []


def test_committed_ci_history_corpus_replays_cleanly_in_memory_and_temporal_assurance_workflow_runs():
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker
    from orchestrator import config, workflow_history_replay as whr

    policy = whr.HistoryReplayPolicy.from_env(config.workflow_history_replay_env({}))
    assert COMMITTED_CORPUS_DIR.is_dir(), f"missing committed corpus dir: {COMMITTED_CORPUS_DIR}"

    # Pure in-memory CI replay across the committed corpus (zero server spin-up!)
    corpus_res = asyncio.run(
        whr.replay_committed_default_corpus(
            corpus_dir=COMMITTED_CORPUS_DIR,
            policy=policy,
        )
    )
    assert corpus_res.ok is True, f"committed corpus replay failed: {corpus_res.failures} / {corpus_res.violations}"
    assert corpus_res.replayed_count >= 2

    # Also verify the PLT-213 Temporal workflow wrapper executes cleanly in time-skipping env
    async def _run_wf():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            acts = whr.HistoryReplayActivities(corpus_dir=COMMITTED_CORPUS_DIR, policy=policy)
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[whr.HistoryReplayAssuranceWorkflow],
                activities=[acts.run_corpus_replayer],
            ):
                return await asyncio.wait_for(
                    env.client.execute_workflow(
                        whr.HistoryReplayAssuranceWorkflow.run,
                        {"require_full_inventory": True},
                        id=policy.workflow_id_pattern,
                        task_queue="chief-plt",
                    ),
                    timeout=30.0,
                )

    wf_out = asyncio.run(_run_wf())
    assert wf_out["ok"] is True
    assert wf_out["replayed_count"] >= 2


def test_negative_fail_closed_disabled_policy_missing_inventory_fixture_tampered_audit_and_markdown(
    tmp_path: pathlib.Path,
):
    from orchestrator import config, workflow_history_replay as whr

    disabled = whr.HistoryReplayPolicy.from_env(
        config.workflow_history_replay_env({"CHIEF_HISTORY_REPLAY_ENABLED": "false"})
    )
    res_dis = asyncio.run(
        whr.replay_history_corpus(
            corpus_dir=tmp_path,
            workflows=(_ChiefFamilyWorkflowV1,),
            policy=disabled,
        )
    )
    assert res_dis.ok is False and "HISTORY_REPLAY_DISABLED_FAIL_CLOSED" in res_dis.violations

    enabled = whr.HistoryReplayPolicy.from_env(config.workflow_history_replay_env({}))
    empty_dir = tmp_path / "empty_corpus"
    empty_dir.mkdir()
    res_missing = asyncio.run(
        whr.replay_history_corpus(
            corpus_dir=empty_dir,
            workflows=(_ChiefFamilyWorkflowV1,),
            policy=enabled,
            expected_workflows=("ChiefFamilyWorkflow",),
        )
    )
    assert res_missing.ok is False
    assert "MISSING_WORKFLOW_FIXTURE:ChiefFamilyWorkflow" in res_missing.violations

    # Tampered audit chain fails closed
    bad_audit = tmp_path / "bad_audit.jsonl"
    bad_audit.write_text(
        json.dumps({"action": "forged", "prev_hash": "0" * 64, "entry_hash": "bad"}) + "\n",
        encoding="utf-8",
    )
    assert any("AUDIT_ENTRY_HASH_MISMATCH" in e for e in whr.verify_replay_audit_chain(bad_audit))

    # Canonical adoption dossier completeness & strict anonymity
    assert DOC_PATH.is_file(), f"missing canonical PLT-213 dossier: {DOC_PATH}"
    doc_text = DOC_PATH.read_text(encoding="utf-8")
    assert whr.validate_history_replay_markdown(doc_text) == []
    assert whr.validate_history_replay_markdown("# Incomplete\n") != []
    assert any("anonymity" in e for e in whr.validate_history_replay_markdown(doc_text + "\nleak@gmail.com\n"))
