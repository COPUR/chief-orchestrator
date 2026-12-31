"""Suite-wide isolation: ChiefFeed runtime hooks installed by worker boot (worker.main ->
install_runtime_debt_store) must not leak into later tests. A leaked Postgres debt store makes
chief_feed_next_approved_order raise on hosts without that container, and Temporal retries it forever."""

import os

import pytest

# Session marker inherited by subprocesses: test processes must never write the
# production agent_economics schema (see orchestrator.test_isolation).
os.environ["AGENT_ECONOMICS_TEST_SESSION"] = "1"


@pytest.fixture(autouse=True)
def _isolate_chief_feed_runtime_hooks():
    from orchestrator import chief_feed as CF

    CF.clear_chief_feed_runtime_hooks()
    yield
    CF.clear_chief_feed_runtime_hooks()


@pytest.fixture(autouse=True)
def _isolate_priority_dispatch(monkeypatch):
    """Unit and integration tests opt in to prioritized stalled backlog ordering explicitly."""
    from orchestrator import quota_pace as QP

    monkeypatch.setattr(QP, "_priority_order_map", lambda: {})
