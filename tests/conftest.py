"""Suite-wide isolation: ChiefFeed runtime hooks installed by worker boot (worker.main ->
install_runtime_debt_store) must not leak into later tests. A leaked Postgres debt store makes
chief_feed_next_approved_order raise on hosts without that container, and Temporal retries it forever."""

import pytest


@pytest.fixture(autouse=True)
def _isolate_chief_feed_runtime_hooks():
    from orchestrator import chief_feed as CF

    CF.clear_chief_feed_runtime_hooks()
    yield
    CF.clear_chief_feed_runtime_hooks()
