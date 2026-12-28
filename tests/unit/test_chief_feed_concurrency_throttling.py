"""RED-first TDD tests for PLT-271: ChiefFeedWorkflow concurrency throttling (max 3/family) and FIFO queueing."""

from __future__ import annotations

import json
import pathlib

from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner

from orchestrator import chief_feed as CF, config as CFG

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "tests/acceptance/features/plt/209_plt_271_workflow_concurrency_throttling.feature"


def test_feature_209_parses_both_scenarios():
    doc = Parser().parse(TokenScanner(FEATURE.read_text(encoding="utf-8")))
    scenarios = [ch["scenario"] for ch in doc["feature"]["children"] if ch.get("scenario")]
    assert len(scenarios) == 2


def test_active_limit_reached_queues_excess_dispatch_emits_outbox_and_resumes_on_completion(tmp_path):
    state_path = tmp_path / "concurrency.json"
    outbox_path = tmp_path / "outbox.jsonl"

    throttler = CF.FamilyConcurrencyThrottler(state_path, max_active=3)
    order = {"card_key": "DEN-135", "order_path": "orders/den-135.md", "attempt_key": "DEN-135:abc123"}

    res = throttler.submit_dispatch("DEN", order, active_count=3, outbox_path=outbox_path)
    assert res["status"] == "QUEUED"
    assert res["throttled"] is True
    assert res["launched"] is False
    assert res["queued_depth"] == 1

    events = [json.loads(line) for line in outbox_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(events) == 1
    assert events[0]["event_type"] == "evt.plt.feed.concurrency_throttled.v1"
    assert events[0]["family"] == "DEN"
    assert events[0]["card_key"] == "DEN-135"

    # Still at capacity -> drain returns None
    assert throttler.drain_next_queued("DEN", active_count=3) is None

    # Capacity frees up (active_count=2 < 3) -> FIFO queued order resumes without being dropped
    resumed = throttler.drain_next_queued("DEN", active_count=2)
    assert resumed is not None and resumed["card_key"] == "DEN-135"
    assert throttler.drain_next_queued("DEN", active_count=2) is None


def test_below_concurrency_limit_launches_immediately_with_zero_throttling_events(tmp_path, monkeypatch):
    state_path = tmp_path / "concurrency.json"
    outbox_path = tmp_path / "outbox.jsonl"
    monkeypatch.setenv("CHIEF_FEED_MAX_CONCURRENT_DISPATCHES", "3")
    assert CFG.chief_feed_env()["max_concurrent_dispatches"] == 3

    throttler = CF.FamilyConcurrencyThrottler(state_path, max_active=3)
    order = {"card_key": "OPF-85", "order_path": "orders/opf-85.md", "attempt_key": "OPF-85:def456"}

    res = throttler.submit_dispatch("OPF", order, active_count=1, outbox_path=outbox_path)
    assert res["status"] == "LAUNCHED"
    assert res["throttled"] is False
    assert res["launched"] is True
    assert not outbox_path.exists()
