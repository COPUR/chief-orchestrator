"""TDD unit tests for PLT-254 (UC-PLT-137 / PLT-FS-88 / PLT-F187).

Covers all 3 reliability bugs offline with fakes/mocks:
1. Gate A worker fault isolation & quarantine (no 404 fallback on unknown project, no crash on WorkflowFailureError).
2. Logical card_key deduplication before drafting in intake/bridge.py.
3. Language-specific rules line (Java 25/BIAN/Spring only for Java repos, generic for Python/non-Java).
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from typing import Any
from unittest.mock import MagicMock

import pytest

from orchestrator import gate_a_worker as GAW
from orchestrator.intake import bridge as IB


def test_bug1_unknown_project_raises_without_404_fallback_and_quarantines(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text("kaneo:\n  expected_owners:\n    PLT: proj-plt-1\n", encoding="utf-8")

    # Must raise UnknownProjectError without making any HTTP call (no /api/project/AOUI/tasks 404)
    http_called = False

    def _boom(*a, **kw):
        nonlocal http_called
        http_called = True
        raise AssertionError("HTTP 404 fallback must not be called for unknown project")

    monkeypatch.setattr("urllib.request.urlopen", _boom)
    with pytest.raises(GAW.UnknownProjectError):
        GAW._resolve_kaneo_task_id("http://127.0.0.1:5173", "k", "AOUI-12", cfg_path=str(cfg))
    assert http_called is False

    # Isolate failing order in process_intake_once, quarantine against tight-loop retries, continue remaining
    intake_dir = tmp_path / "intake"
    intake_dir.mkdir()
    (intake_dir / "plt-260-aaa.md").write_text("ORDERS v2\nCard: PLT-260\nRepository: COPUR/chief-orchestrator\n", encoding="utf-8")
    (intake_dir / "plt-261-bbb.md").write_text("ORDERS v2\nCard: PLT-261\nRepository: COPUR/chief-orchestrator\n", encoding="utf-8")
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}", encoding="utf-8")
    quarantine_file = tmp_path / "quarantine.json"

    started: list[str] = []

    class _FakeClient:
        async def start_workflow(self, wf, arg, **kw):
            ck = arg.get("card_key", "")
            started.append(ck)
            if ck == "PLT-260":
                raise RuntimeError("WorkflowFailureError: terminated")
            return MagicMock()

    r1 = asyncio.run(
        GAW.process_intake_once(
            _FakeClient(),
            intake_dir=intake_dir,
            approvals_path=approvals,
            quarantine_path=quarantine_file,
        )
    )
    assert "PLT-260" in started and "PLT-261" in started
    assert r1["quarantined"] >= 1

    # Second poll must NOT retry quarantined PLT-260
    started.clear()
    asyncio.run(
        GAW.process_intake_once(
            _FakeClient(),
            intake_dir=intake_dir,
            approvals_path=approvals,
            quarantine_path=quarantine_file,
        )
    )
    assert "PLT-260" not in started


def test_bug2_bridge_dedupes_by_logical_card_key_before_drafting(tmp_path):
    approvals = tmp_path / "order-approvals.json"
    approvals.write_text(
        json.dumps(
            {
                "PLT-249": {"approved": True, "order_sha256": "aaa"},
                "deadbeef1234": {"approved": True, "card_key": "PLT-250", "order_sha256": "deadbeef1234"},
            }
        ),
        encoding="utf-8",
    )
    enqueued = {"PLT-251"}

    assert IB.card_has_existing_approval_or_active_order("PLT-249", approvals_path=approvals, active_card_keys=enqueued) is True
    assert IB.card_has_existing_approval_or_active_order("PLT-250", approvals_path=approvals, active_card_keys=enqueued) is True
    assert IB.card_has_existing_approval_or_active_order("PLT-251", approvals_path=approvals, active_card_keys=enqueued) is True
    assert IB.card_has_existing_approval_or_active_order("PLT-254", approvals_path=approvals, active_card_keys=enqueued) is False


def test_bug3_bridge_rules_line_is_language_specific_java_vs_non_java():
    py_line = IB.rules_line_for_repo("COPUR/chief-orchestrator")
    assert "Java 25" not in py_line
    assert "BIAN/Spring" not in py_line
    assert "coverage >= 85%" in py_line

    java_line = IB.rules_line_for_repo("COPUR/EV_PNC_payments", repo_language="java")
    assert "Java 25, BIAN/Spring transaction rules" in java_line
