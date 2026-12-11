"""Unit tests (TDD): ChiefRegistry effective_status + sweep_stale, and AgentHandoffGuard SHA-256 + non-deletion."""
from __future__ import annotations

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))

import pytest
from orchestrator.chiefs import handoff as AH, registry as CR
from orchestrator.kaneo_assign import verify_audit_chain


def test_chief_registry_effective_status_and_sweep_stale(tmp_path):
    now = [1796900000.0]
    reg = CR.ChiefRegistry(tmp_path / "chiefs", ttl_s=900, clock=lambda: now[0])
    reg.register("den-chief", "DEN", "chief-den", ["tdd"], "kaneo-user-den1", "keychain:chief.den", "test")
    reg.register("plt-chief", "PLT", "chief-plt", ["infra"], "kaneo-user-plt1", "keychain:chief.plt", "test")

    assert reg.get("den-chief")["effective_status"] == "live"
    reg.enqueue_work("den-chief", {"card_key": "DEN-107", "workflow_id": "wf-den-107"})
    reg.enqueue_work("den-chief", {"card_key": "DEN-108", "workflow_id": "wf-den-108"})
    reg.next_work("den-chief")

    # Advance 1000s (>900s TTL, >300s requeue_wait_s), keep plt-chief fresh
    now[0] += 1000.0
    reg.heartbeat("plt-chief", "test")

    den_view = reg.get("den-chief")
    plt_view = reg.get("plt-chief")
    assert den_view["healthy"] is False and den_view["effective_status"] == "stale"
    assert plt_view["healthy"] is True and plt_view["effective_status"] == "live"

    res = reg.sweep_stale(requeue_wait_s=300)
    assert res["stale_chiefs"] == ["den-chief"]
    assert {r["card_key"] for r in res["requeued"]} == {"DEN-107", "DEN-108"}
    assert reg.work_for("den-chief", "DEN-107")["state"] == "requeued"
    assert verify_audit_chain(reg.audit_path) is True

    reg.deregister("den-chief", "test")
    assert reg.get("den-chief")["effective_status"] == "deregistered"


def test_agent_handoff_guard_blocks_protected_deletions_and_seals_sha256(tmp_path):
    guard = AH.AgentHandoffGuard(
        tmp_path / "handoffs",
        protected_paths=["skills", "rules", "briefs", "adr", "docs/guardrails", "transcript.jsonl", "handoff.md"],
        clock=lambda: 1796900000.0,
    )
    for bad in ("skills/foo.md", "docs/guardrails/PRD-Details.md", "var/logs/transcript.jsonl", "adr/ADR-026.md", ""):
        with pytest.raises(AH.ProtectedArtifactError):
            guard.validate_deletion_target(bad)
    assert guard.validate_deletion_target("var/tmp/scratch-build.log") is True

    with pytest.raises(AH.HandoffError, match="summary"):
        guard.retire_agent("old-agent", "   ", ["d1"], [], [])
    with pytest.raises(AH.HandoffError, match="decisions"):
        guard.retire_agent("old-agent", "done", [], [], [])

    rec = guard.retire_agent(
        "old-agent",
        summary="Completed ORCH-1..4 docs",
        decisions=["Use API-first Hermes"],
        finished=["ORCH-1"],
        remaining=["ORCH-5"],
        by="plt-chief",
    )
    assert len(rec["sha256"]) == 64
    assert guard.verify_handoff("old-agent")["valid"] is True
    assert guard.verify_handoff("missing")["valid"] is False
    assert len(guard.list_handoffs()) == 1
    assert verify_audit_chain(guard.audit_path) is True

    # Tamper detection on handoffs.json
    raw = json.loads(guard.index_path.read_text())
    raw["agents"]["old-agent"]["summary"] = "tampered"
    guard.index_path.write_text(json.dumps(raw))
    assert guard.verify_handoff("old-agent")["valid"] is False
