"""Unit-test fixtures."""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_forge_pr_state_lookup():
    """Unit tests never query the forge for PR state; staleness tests inject their own lookup."""
    from orchestrator import chief_feed as CF

    had = "pr_state_lookup" in CF._RUNTIME_HOOKS
    prev = CF._RUNTIME_HOOKS.get("pr_state_lookup")
    CF._RUNTIME_HOOKS["pr_state_lookup"] = lambda repo, number: None
    try:
        yield
    finally:
        if had:
            CF._RUNTIME_HOOKS["pr_state_lookup"] = prev
        else:
            CF._RUNTIME_HOOKS.pop("pr_state_lookup", None)
