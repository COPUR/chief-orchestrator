"""RED-first consolidated unit and Temporal time-skipping tests for PLT-751 (UC-PLT-751).

Replaces conflicting PRs #111, #167, #168, and #169 on current main:
  - FP1: Temporal workflow versioning inventory and AST determinism diff guard.
  - FP2: Stale feed lock lease recovery (>300s) and dead-letter quarantine for malformed specs.
  - FP3: Chief worker heartbeat monitoring (60s) with standby alert/failover hook.
  - FP4: Per-family workflow concurrency throttling (max 3) with FIFO backlog queueing.
"""
from __future__ import annotations

import ast
import asyncio
import concurrent.futures
import json
import os
import pathlib
import time

from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "features" / "temporal_native_reliability_controls.feature"


def test_plt_751_feature_file_parses_with_traceability():
    assert FEATURE.is_file(), f"missing Gherkin spec: {FEATURE}"
    doc = Parser().parse(TokenScanner(FEATURE.read_text(encoding="utf-8")))
    feat = doc["feature"]
    tags = {t["name"] for t in feat.get("tags") or []}
    for tag in ("@PLT-751", "@UC-PLT-751", "@PLT-FS-751", "@PLT-F-751"):
        assert tag in tags, f"missing tag {tag}"
    scenarios = [ch["scenario"]["name"] for ch in feat["children"] if ch.get("scenario")]
    assert "AST guard catches unversioned workflow replay breaks" in scenarios
    assert "Stale feed lock is reclaimed cleanly" in scenarios
    assert "Per-family concurrency caps at 3 in FIFO order" in scenarios


def test_plt_751_fp1_workflow_versioning_inventory_and_ast_diff_guard():
    from orchestrator import workflow_versioning as WV

    # 1. Live repo inventory discovers Temporal workflows
    inv = WV.build_workflow_inventory(ROOT / "src" / "orchestrator")
    wf_names = {entry["workflow"] for entry in inv["workflows"]}
    assert "CardWorkflow" in wf_names
    assert "ChiefWorkflow" in wf_names
    assert inv["count"] >= 5

    # 2. Unpatched signature change is flagged with exact file and symbol
    base_src = (
        "from temporalio import workflow\n"
        "@workflow.defn\n"
        "class SampleWorkflow:\n"
        "    @workflow.run\n"
        "    async def run(self, a: dict) -> dict:\n"
        "        return await workflow.execute_activity('step_a', a)\n"
    )
    breaking_sig = (
        "from temporalio import workflow\n"
        "@workflow.defn\n"
        "class SampleWorkflow:\n"
        "    @workflow.run\n"
        "    async def run(self, a: dict, extra: str) -> dict:\n"
        "        return await workflow.execute_activity('step_a', a)\n"
    )
    res_sig = WV.check_workflow_diff("src/orchestrator/sample.py", base_src, breaking_sig)
    assert res_sig["ok"] is False
    assert any(
        v["file"] == "src/orchestrator/sample.py"
        and v["symbol"] == "SampleWorkflow.run"
        and v["code"] == "unversioned_signature_change"
        for v in res_sig["violations"]
    )

    # 3. Unpatched command sequence change is flagged
    breaking_cmd = (
        "from temporalio import workflow\n"
        "@workflow.defn\n"
        "class SampleWorkflow:\n"
        "    @workflow.run\n"
        "    async def run(self, a: dict) -> dict:\n"
        "        await workflow.execute_activity('step_new', a)\n"
        "        return await workflow.execute_activity('step_a', a)\n"
    )
    res_cmd = WV.check_workflow_diff("src/orchestrator/sample.py", base_src, breaking_cmd)
    assert res_cmd["ok"] is False
    assert any(v["code"] == "unpatched_workflow_change" and v["symbol"] == "SampleWorkflow.run" for v in res_cmd["violations"])

    # 4. Safe patched change with workflow.patched(...) passes
    safe_patched = (
        "from temporalio import workflow\n"
        "@workflow.defn\n"
        "class SampleWorkflow:\n"
        "    @workflow.run\n"
        "    async def run(self, a: dict) -> dict:\n"
        "        if workflow.patched('sample-add-step-new-v1'):\n"
        "            await workflow.execute_activity('step_new', a)\n"
        "        return await workflow.execute_activity('step_a', a)\n"
    )
    res_safe = WV.check_workflow_diff("src/orchestrator/sample.py", base_src, safe_patched)
    assert res_safe["ok"] is True, res_safe["violations"]

    # 5. Nondeterministic call inside workflow is flagged
    nondet_src = (
        "import time\n"
        "from temporalio import workflow\n"
        "@workflow.defn\n"
        "class SampleWorkflow:\n"
        "    @workflow.run\n"
        "    async def run(self, a: dict) -> dict:\n"
        "        _ = time.time()\n"
        "        return await workflow.execute_activity('step_a', a)\n"
    )
    res_nd = WV.check_workflow_diff("src/orchestrator/sample.py", base_src, nondet_src)
    assert res_nd["ok"] is False
    assert any(v["code"] == "nondeterministic_workflow_call" for v in res_nd["violations"])


def test_plt_751_fp2_stale_lock_recovery_and_dead_letter_quarantine(tmp_path):
    from orchestrator import config as C
    from orchestrator import reliability_controls as RC

    cfg = C.reliability_controls_env(env={})
    assert cfg["stale_lock_ttl_s"] == 300.0
    assert cfg["heartbeat_timeout_s"] == 60.0
    assert cfg["max_concurrent_per_family"] == 3
    with pytest.raises(C.ConfigError):
        C.reliability_controls_env(env={"RELIABILITY_STALE_LOCK_TTL_S": "5"})
    with pytest.raises(C.ConfigError):
        C.reliability_controls_env(env={"RELIABILITY_MAX_CONCURRENT_PER_FAMILY": "0"})

    # 1. Stale feed lock (>300s, dead holder) is reclaimed and logged
    locks_dir = tmp_path / "locks"
    recovery_log = tmp_path / "lock-recovery.jsonl"
    store = RC.FeedLockLeaseStore(locks_dir, lease_ttl_s=300.0, recovery_log=recovery_log)

    stale_lock = locks_dir / "chief-den.lock"
    locks_dir.mkdir(parents=True, exist_ok=True)
    stale_lock.write_text(
        json.dumps({"family": "DEN", "holder": "worker-dead", "pid": 999999, "acquired_epoch": 1000.0}),
        encoding="utf-8",
    )

    # Active valid lock with live holder (current PID, fresh timestamp) is untouched
    active_lock = locks_dir / "chief-plt.lock"
    active_lock.write_text(
        json.dumps({"family": "PLT", "holder": "worker-live", "pid": os.getpid(), "acquired_epoch": 1350.0}),
        encoding="utf-8",
    )

    res = store.recover_stale_locks(now_epoch=1400.0, pid_alive=lambda pid: pid == os.getpid())
    assert len(res["reclaimed"]) == 1 and res["reclaimed"][0]["family"] == "DEN"
    assert not stale_lock.exists()
    assert active_lock.exists()
    assert "PLT" in res["active"]
    log_lines = [json.loads(ln) for ln in recovery_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(log_lines) == 1 and log_lines[0]["family"] == "DEN"

    # Acquire and release a fresh lease cleanly
    lease = store.acquire("DEN", holder="worker-2", now_epoch=1405.0)
    assert lease["acquired"] is True
    assert store.acquire("DEN", holder="worker-3", now_epoch=1406.0, pid_alive=lambda _p: True)["acquired"] is False
    assert store.release("DEN", holder="worker-2") is True

    # 2. Dead-letter quarantine for malformed specs
    intake_dir = tmp_path / "intake"
    quarantine_dir = tmp_path / "quarantine"
    intake_dir.mkdir(parents=True, exist_ok=True)
    bad_spec = intake_dir / "bad-order.md"
    bad_spec.write_text("not an orders v2 header\nmissing everything\n", encoding="utf-8")
    good_spec = intake_dir / "good-order.md"
    good_spec.write_text(
        "ORDERS v2\nCard: PLT-999\nFamily: PLT\nRepository: COPUR/chief-orchestrator\nScope: Valid order\n",
        encoding="utf-8",
    )

    dlq = RC.DeadLetterQuarantine(quarantine_dir)
    assert dlq.validate_order_file(good_spec)["ok"] is True
    bad_check = dlq.validate_order_file(bad_spec)
    assert bad_check["ok"] is False

    q_res = dlq.quarantine_if_malformed(bad_spec)
    assert q_res["quarantined"] is True
    assert not bad_spec.exists()
    assert pathlib.Path(q_res["quarantined_path"]).is_file()
    assert pathlib.Path(q_res["reason_path"]).is_file()
    assert dlq.quarantine_if_malformed(good_spec)["quarantined"] is False
    assert good_spec.exists()


def test_plt_751_fp3_worker_heartbeat_monitoring_and_standby_failover():
    from orchestrator import reliability_controls as RC

    failovers: list[dict] = []
    mon = RC.WorkerHeartbeatMonitor(
        timeout_s=60.0,
        on_failover=lambda fam, stale_w, standby_w, elapsed: failovers.append(
            {"family": fam, "stale": stale_w, "standby": standby_w, "elapsed": elapsed}
        ),
    )
    mon.register_standby("DEN", "worker-den-standby")
    mon.record_heartbeat("DEN", "worker-den-1", now_epoch=1000.0)
    mon.record_heartbeat("PLT", "worker-plt-1", now_epoch=1040.0)

    # At t=1050 (50s elapsed for DEN): all healthy
    ev1 = mon.evaluate(now_epoch=1050.0)
    assert ev1["stale"] == []
    assert failovers == []

    # At t=1075 (75s elapsed for DEN > 60s): triggers standby failover once
    ev2 = mon.evaluate(now_epoch=1075.0)
    assert len(ev2["stale"]) == 1 and ev2["stale"][0]["family"] == "DEN"
    assert len(failovers) == 1 and failovers[0]["standby"] == "worker-den-standby"

    # Re-evaluating at t=1085 does NOT storm duplicate failovers
    mon.evaluate(now_epoch=1085.0)
    assert len(failovers) == 1

    # Fresh heartbeat clears failover state
    mon.record_heartbeat("DEN", "worker-den-standby", now_epoch=1090.0)
    ev3 = mon.evaluate(now_epoch=1100.0)
    assert ev3["stale"] == []


def test_plt_751_fp4_per_family_concurrency_throttling_fifo_and_temporal_workflow(tmp_path):
    from orchestrator import reliability_controls as RC

    throttle = RC.FamilyConcurrencyThrottle(max_concurrent=3)

    # Submit 5 workflows for family DEN -> first 3 run, last 2 queue in strict FIFO order
    outcomes = [throttle.submit("DEN", f"wf-{i}", {"seq": i}) for i in range(1, 6)]
    assert [o["status"] for o in outcomes] == ["started", "started", "started", "queued", "queued"]
    snap = throttle.snapshot("DEN")
    assert snap["active"] == ["wf-1", "wf-2", "wf-3"]
    assert snap["queued"] == ["wf-4", "wf-5"]

    # Duplicate submission is idempotent and never drops or duplicates
    dup = throttle.submit("DEN", "wf-4", {"seq": 4})
    assert dup["status"] == "already_queued"
    assert throttle.snapshot("DEN")["queued"] == ["wf-4", "wf-5"]

    # Separate family PLT has its own independent capacity of 3
    assert throttle.submit("PLT", "plt-1", {})["status"] == "started"

    # Completing wf-2 promotes wf-4 (strict FIFO), then completing wf-1 promotes wf-5
    c1 = throttle.complete("DEN", "wf-2")
    assert c1["promoted"]["workflow_id"] == "wf-4"
    c2 = throttle.complete("DEN", "wf-1")
    assert c2["promoted"]["workflow_id"] == "wf-5"
    assert throttle.snapshot("DEN")["active"] == ["wf-3", "wf-4", "wf-5"]
    assert throttle.snapshot("DEN")["queued"] == []

    # Temporal-native time-skipping workflow test
    locks_dir = tmp_path / "wf-locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    (locks_dir / "chief-con.lock").write_text(
        json.dumps({"family": "CON", "holder": "old", "pid": 999999, "acquired_epoch": 1.0}),
        encoding="utf-8",
    )

    async def _run():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            tq = "chief-plt-reliability-test"
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                async with Worker(
                    env.client,
                    task_queue=tq,
                    workflows=[RC.ReliabilityControlsWorkflow],
                    activities=[RC.reliability_controls_sweep_activity],
                    activity_executor=ex,
                ):
                    return await env.client.execute_workflow(
                        RC.ReliabilityControlsWorkflow.run,
                        {
                            "locks_dir": str(locks_dir),
                            "recovery_log": str(tmp_path / "wf-rec.jsonl"),
                            "stale_lock_ttl_s": 300.0,
                            "now_epoch": 500.0,
                        },
                        id="/plt/reliability/sweep/v01/test",
                        task_queue=tq,
                    )

    wf_res = asyncio.run(_run())
    assert wf_res["reclaimed_count"] == 1


def test_plt_751_zero_redis_and_single_loader_hygiene():
    for rel in ("src/orchestrator/workflow_versioning.py", "src/orchestrator/reliability_controls.py"):
        src = (ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "redis" not in alias.name.lower()
            elif isinstance(node, ast.ImportFrom):
                assert "redis" not in (node.module or "").lower()
        assert "os.environ.get(" not in src and "os.getenv(" not in src and "os.environ[" not in src
