"""RED-first TDD tests for PLT-269: ChiefFeedWorkflow stale lock lease recovery (>300s) and spec quarantine resilience."""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import pathlib

from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import chief_feed as CF, config as CFG

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "tests/acceptance/features/plt/207_plt_269_stale_lock_quarantine_resilience.feature"


def test_feature_207_parses_both_scenarios():
    doc = Parser().parse(TokenScanner(FEATURE.read_text(encoding="utf-8")))
    scenarios = [ch["scenario"] for ch in doc["feature"]["children"] if ch.get("scenario")]
    assert len(scenarios) == 2


def test_stale_feed_lock_reclaimed_after_300s_expiry_and_fresh_lock_respected(tmp_path):
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    now = 1_700_000_500.0

    # Write a stale lease held for 350s (>300s default TTL) for DEN
    lease_file = lock_dir / "chief-feed-den.lease.json"
    lease_file.write_text(
        json.dumps({"family": "DEN", "owner": "crashed-worker", "acquired_at": now - 350.0, "ttl_s": 300}),
        encoding="utf-8",
    )

    rec = CF.reclaim_stale_feed_lock(lock_dir, "DEN", ttl_s=300, now=now, owner="active-worker")
    assert rec["reclaimed"] is True
    assert rec["stale_age_s"] >= 350.0
    updated = json.loads(lease_file.read_text(encoding="utf-8"))
    assert updated["owner"] == "active-worker"
    assert updated["acquired_at"] == now

    # Fresh lock (held for 50s <= 300s) must NOT be stolen
    fresh = CF.reclaim_stale_feed_lock(lock_dir, "DEN", ttl_s=300, now=now + 50.0, owner="other-worker")
    assert fresh["reclaimed"] is False
    assert fresh["active_lock"] is True
    assert json.loads(lease_file.read_text(encoding="utf-8"))["owner"] == "active-worker"


def test_malformed_family_spec_quarantined_emits_outbox_event_and_other_family_continues(tmp_path):
    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    quarantine_dir = tmp_path / "quarantine"
    outbox_path = tmp_path / "outbox.jsonl"
    approvals_path = tmp_path / "approvals.json"

    # Malformed CON spec (invalid/unparseable content without Card: header)
    bad_con = orders_dir / "01-con-corrupt.md"
    bad_con.write_bytes(b"\xff\xfe\x00MALFORMED_BINARY_SPEC{{{")
    bad_sha = hashlib.sha256(bad_con.read_bytes()).hexdigest()

    # Healthy OPF spec
    ok_opf = orders_dir / "02-opf-70.md"
    ok_opf.write_text("ORDERS v2\nCard: OPF-70\nFamily: OPF\nRepository: COPUR/OPF_Agentive_Platform_V4\n", encoding="utf-8")
    opf_sha = hashlib.sha256(ok_opf.read_bytes()).hexdigest()

    approvals_path.write_text(
        json.dumps({"CON-BAD": {"order_sha256": bad_sha}, "OPF-70": {"order_sha256": opf_sha}}),
        encoding="utf-8",
    )

    # Evaluating CON quarantines the malformed spec and emits evt.plt.feed.spec_quarantined.v1
    res_con = CF.find_next_approved_order_for_family(
        "CON",
        orders_dir=orders_dir,
        approvals_path=approvals_path,
        hold_dir=hold_dir,
        quarantine_dir=quarantine_dir,
        outbox_path=outbox_path,
    )
    assert res_con is None
    assert not bad_con.exists()
    q_file = quarantine_dir / "con" / "01-con-corrupt.md"
    assert q_file.is_file()
    q_meta = json.loads((quarantine_dir / "con" / "01-con-corrupt.md.quarantine.json").read_text(encoding="utf-8"))
    assert q_meta["reason"] == "SPEC_PARSE_FAILURE"

    events = [json.loads(line) for line in outbox_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(events) == 1
    assert events[0]["event_type"] == "evt.plt.feed.spec_quarantined.v1"
    assert events[0]["reason"] == "SPEC_PARSE_FAILURE"
    assert events[0]["family"] == "CON"

    # Healthy OPF family continues processing unaffected
    res_opf = CF.find_next_approved_order_for_family(
        "OPF",
        orders_dir=orders_dir,
        approvals_path=approvals_path,
        hold_dir=hold_dir,
        quarantine_dir=quarantine_dir,
        outbox_path=outbox_path,
    )
    assert res_opf is not None and res_opf["card_key"] == "OPF-70"


def test_temporal_chief_feed_workflow_recovers_stale_lock_and_resumes_schedule(tmp_path, monkeypatch):
    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    hold_dir = tmp_path / "locks"
    hold_dir.mkdir()
    approvals_path = tmp_path / "approvals.json"

    o_den = orders_dir / "01-den-200.md"
    o_den.write_text("ORDERS v2\nCard: DEN-200\nFamily: DEN\nRepository: COPUR/daily-ev-news-agent\n", encoding="utf-8")
    sha_den = hashlib.sha256(o_den.read_bytes()).hexdigest()
    approvals_path.write_text(json.dumps({"DEN-200": {"order_sha256": sha_den}}), encoding="utf-8")

    # Plant a 350s-old stale lease for DEN
    import time as _time
    lease_file = hold_dir / "chief-feed-den.lease.json"
    lease_file.write_text(
        json.dumps({"family": "DEN", "owner": "crashed-worker", "acquired_at": _time.time() - 350.0, "ttl_s": 300}),
        encoding="utf-8",
    )

    monkeypatch.setenv("CHIEF_FEED_ORDERS_DIR", str(orders_dir))
    monkeypatch.setenv("CHIEF_FEED_APPROVALS_PATH", str(approvals_path))
    monkeypatch.setenv("CHIEF_FEED_HOLD_DIR", str(hold_dir))
    monkeypatch.setenv("CHIEF_FEED_LOCK_TTL_S", "300")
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
                    task_queue="chief-den-stale",
                    workflows=[CF.ChiefFeedWorkflow, CF.BaMvpIterationWorkflow],
                    activities=[CF.chief_feed_inspect_board, CF.chief_feed_next_approved_order, CF.chief_feed_enqueue_order, CF.ba_mvp_iteration_generate],
                    activity_executor=ex,
                ):
                    res = await env.client.execute_workflow(
                        CF.ChiefFeedWorkflow.run,
                        {"family": "DEN", "paused": False},
                        id="/plt/orchestrator/chief-feed/v01/DEN-stale",
                        task_queue="chief-den-stale",
                    )
                    assert res["branch"] == "dispatch"
                    assert res["next_card"] == "DEN-200"
                    assert len(enqueued) == 1
                    assert CFG.chief_feed_env()["lock_ttl_s"] == 300

        asyncio.run(_run())
    finally:
        CF.clear_chief_feed_runtime_hooks()
