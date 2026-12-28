"""RED-first TDD tests for PLT-270: ChiefFeedWorkflow worker heartbeat monitoring (60s) and standby failover."""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import pathlib
import time

from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import chief_feed as CF, config as CFG

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "tests/acceptance/features/plt/208_plt_270_chief_feed_heartbeat_failover.feature"


def test_feature_208_parses_both_scenarios():
    doc = Parser().parse(TokenScanner(FEATURE.read_text(encoding="utf-8")))
    scenarios = [ch["scenario"] for ch in doc["feature"]["children"] if ch.get("scenario")]
    assert len(scenarios) == 2


def test_missed_three_heartbeats_triggers_failover_and_emits_outbox_event(tmp_path):
    state_path = tmp_path / "heartbeats.json"
    outbox_path = tmp_path / "outbox.jsonl"
    now = 1_700_001_000.0

    mon = CF.WorkerHeartbeatMonitor(state_path, timeout_s=60, miss_threshold=3)
    mon.record_heartbeat("PLT", "worker-primary-01", role="primary", now=now - 185.0)
    mon.register_standby("PLT", "worker-standby-02")

    res = mon.check_cluster_health("PLT", now=now, outbox_path=outbox_path)
    assert res["failover_triggered"] is True
    assert res["primary_status"] == "UNHEALTHY"
    assert res["active_worker"] == "worker-standby-02"
    assert res["failed_worker"] == "worker-primary-01"

    events = [json.loads(line) for line in outbox_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(events) == 1
    assert events[0]["event_type"] == "evt.plt.feed.worker_failover_triggered.v1"
    assert events[0]["failed_worker"] == "worker-primary-01"
    assert events[0]["promoted_worker"] == "worker-standby-02"


def test_healthy_heartbeat_within_60s_maintains_primary_with_zero_failover_events(tmp_path):
    state_path = tmp_path / "heartbeats.json"
    outbox_path = tmp_path / "outbox.jsonl"
    now = 1_700_001_000.0

    mon = CF.WorkerHeartbeatMonitor(state_path, timeout_s=60, miss_threshold=3)
    mon.record_heartbeat("PLT", "worker-primary-01", role="primary", now=now - 30.0)
    mon.register_standby("PLT", "worker-standby-02")

    res = mon.check_cluster_health("PLT", now=now, outbox_path=outbox_path)
    assert res["failover_triggered"] is False
    assert res["primary_status"] == "HEALTHY"
    assert res["active_worker"] == "worker-primary-01"
    assert not outbox_path.exists()


def test_temporal_chief_feed_workflow_failover_resumes_pending_family_dispatch(tmp_path, monkeypatch):
    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"
    hb_path = tmp_path / "heartbeats.json"
    outbox_path = tmp_path / "outbox.jsonl"

    o_plt = orders_dir / "01-plt-271.md"
    o_plt.write_text("ORDERS v2\nCard: PLT-271\nFamily: PLT\nRepository: COPUR/chief-orchestrator\n", encoding="utf-8")
    sha_plt = hashlib.sha256(o_plt.read_bytes()).hexdigest()
    approvals_path.write_text(json.dumps({"PLT-271": {"order_sha256": sha_plt}}), encoding="utf-8")

    now = time.time()
    mon = CF.WorkerHeartbeatMonitor(hb_path, timeout_s=60, miss_threshold=3)
    mon.record_heartbeat("PLT", "worker-primary-01", role="primary", now=now - 200.0)
    mon.register_standby("PLT", "worker-standby-02")

    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals_path))
    monkeypatch.setenv("CHIEF_FEED_HOLD_DIR", str(hold_dir))
    monkeypatch.setenv("CHIEF_FEED_HEARTBEAT_STATE_PATH", str(hb_path))
    monkeypatch.setenv("CHIEF_FEED_OUTBOX_PATH", str(outbox_path))
    monkeypatch.setenv("CHIEF_FEED_HEARTBEAT_TIMEOUT_S", "60")
    monkeypatch.setenv("CHIEF_FEED_HEARTBEAT_MISS_THRESHOLD", "3")
    monkeypatch.setattr(CF.workflow, "upsert_search_attributes", lambda *a, **kw: None)

    enqueued: list[dict] = []
    CF.set_chief_feed_runtime_hooks(
        board_querier=lambda wf_id: {"running": 0, "queued": [], "vm_dispatches": []},
        signaller=lambda wf_id, sig, pl: enqueued.append(pl),
    )
    try:
        async def _run():
            async with await WorkflowEnvironment.start_time_skipping() as env:
                ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
                async with Worker(
                    env.client,
                    task_queue="chief-plt-failover",
                    workflows=[CF.ChiefFeedWorkflow, CF.BaMvpIterationWorkflow],
                    activities=[CF.chief_feed_inspect_board, CF.chief_feed_next_approved_order, CF.chief_feed_enqueue_order, CF.ba_mvp_iteration_generate],
                    activity_executor=ex,
                ):
                    res = await env.client.execute_workflow(
                        CF.ChiefFeedWorkflow.run,
                        {"family": "PLT", "paused": False},
                        id="/plt/orchestrator/chief-feed/v01/PLT-failover",
                        task_queue="chief-plt-failover",
                    )
                    assert res["branch"] == "dispatch"
                    assert res["next_card"] == "PLT-271"
                    assert len(enqueued) == 1
                    assert CFG.chief_feed_env()["heartbeat_timeout_s"] == 60
                    events = [json.loads(line) for line in outbox_path.read_text(encoding="utf-8").splitlines() if line.strip()]
                    assert len(events) == 1 and events[0]["event_type"] == "evt.plt.feed.worker_failover_triggered.v1"

        asyncio.run(_run())
    finally:
        CF.clear_chief_feed_runtime_hooks()
