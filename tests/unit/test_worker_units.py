"""Unit tests for orchestrator.worker (test-only coverage lift for PLT-264)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestrator import chief_feed as CF
from orchestrator import worker as W


def test_worker_registers_chief_feed_workflows_and_activities():
    assert CF.ChiefFeedWorkflow in W.WORKFLOWS
    assert CF.BaMvpIterationWorkflow in W.WORKFLOWS
    for act in (
        CF.chief_feed_inspect_board,
        CF.chief_feed_next_approved_order,
        CF.chief_feed_enqueue_order,
        CF.ba_mvp_iteration_generate,
    ):
        assert act in W.ACTS


def test_build_workers_single_and_colocated():
    fake_client = MagicMock()
    fake_worker = MagicMock(name="main_worker")
    fake_intake_worker = MagicMock(name="intake_worker")

    cfg_plain = {"worker": {"queue": "chief-plt"}, "intake": {"colocate_on": ""}}
    with patch.object(W, "Worker", return_value=fake_worker) as mock_worker:
        ws = W.build_workers(fake_client, cfg_plain)
    assert ws == [fake_worker]
    mock_worker.assert_called_once()
    assert mock_worker.call_args.kwargs["task_queue"] == "chief-plt"

    cfg_coloc = {"worker": {"queue": "chief-plt"}, "intake": {"colocate_on": "chief-plt"}}
    with patch.object(W, "Worker", return_value=fake_worker), patch(
        "orchestrator.intake.worker.build_worker", return_value=[fake_intake_worker]
    ) as mock_iw:
        ws2 = W.build_workers(fake_client, cfg_coloc)
    assert ws2 == [fake_worker, fake_intake_worker]
    mock_iw.assert_called_once_with(fake_client, cfg_coloc)


def test_intake_bridge_poller_skips_when_not_colocated():
    cfg = {"worker": {"queue": "chief-plt"}, "intake": {"colocate_on": "chief-other"}}
    with patch("orchestrator.intake.bridge.should_colocate_intake", return_value=False), patch(
        "orchestrator.intake.bridge.poll_once"
    ) as mock_poll:
        asyncio.run(W._intake_bridge_poller(MagicMock(), cfg))
    mock_poll.assert_not_called()


def test_intake_bridge_poller_runs_poll_signaller_and_handles_errors():
    handle = MagicMock()
    handle.signal = AsyncMock(return_value=None)
    client = MagicMock()
    client.get_workflow_handle.return_value = handle

    cfg = {
        "worker": {"queue": "chief-plt"},
        "intake": {"colocate_on": "chief-plt", "sources": {"kaneo": {"poll_interval_s": 0}}},
    }

    calls = {"n": 0}

    def fake_poll_once(c, signaller):
        calls["n"] += 1
        if calls["n"] == 1:
            signaller("wf-1", "enqueue", {"card": "PLT-264"}, "chief-plt")
        else:
            raise RuntimeError("transient poll failure")

    sleep_calls = {"n": 0}

    async def fake_sleep(_interval):
        sleep_calls["n"] += 1
        if sleep_calls["n"] >= 2:
            raise asyncio.CancelledError()

    with patch("orchestrator.intake.bridge.should_colocate_intake", return_value=True), patch(
        "orchestrator.intake.bridge.poll_once", side_effect=fake_poll_once
    ), patch.object(W.asyncio, "sleep", side_effect=fake_sleep):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(W._intake_bridge_poller(client, cfg))

    assert calls["n"] == 2
    client.get_workflow_handle.assert_called_once_with("wf-1")
    handle.signal.assert_awaited_once_with("enqueue", {"card": "PLT-264"})


def test_main_runs_workers_and_colocated_poller_and_stops_rotator():
    rot = MagicMock()
    fake_client = MagicMock()
    fake_worker = MagicMock()
    fake_worker.run = AsyncMock(return_value=None)
    cfg = {"worker": {"queue": "chief-plt"}, "intake": {"colocate_on": "chief-plt"}}

    with patch.object(W.WB, "boot", return_value=rot), patch(
        "orchestrator.config.load", return_value=cfg
    ), patch.object(W.WB, "connect_with_retry", new=AsyncMock(return_value=fake_client)), patch.object(
        W, "build_workers", return_value=[fake_worker]
    ), patch.object(
        W, "_intake_bridge_poller", new=AsyncMock(return_value=None)
    ) as mock_poller:
        asyncio.run(W.main())

    fake_worker.run.assert_awaited_once()
    mock_poller.assert_awaited_once_with(fake_client, cfg)
    rot.stop.assert_called_once()
