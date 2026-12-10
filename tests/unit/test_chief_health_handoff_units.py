"""Unit (TDD red -> green): Chief stale TTL effective_status + sweep_stale + AgentHandoffGuard non-deletion."""
from __future__ import annotations
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest

from orchestrator import config as C, kaneo_assign as KA
from orchestrator.chiefs import handoff as HF, registry as R


class Clock:
    def __init__(self, t=5000.0):
        self.t = t

    def __call__(self):
        return self.t


def test_effective_status_and_sweep_stale_requeues_work(tmp_path):
    clk = Clock(5000.0)
    reg = R.ChiefRegistry(tmp_path / "chiefs", ttl_s=900, clock=clk)
    reg.register("den-chief", "DEN", "chief-den", ["tdd"], "FP3XXQXgsueYPRTktCuoxuanTJsbiNjw",
                 "keychain:chief.den.orch-token", by="chief:den-chief")
    reg.enqueue_work("den-chief", {"card_key": "ORCH-5", "workflow_id": "card-ORCH-5"})
    assert reg.get("den-chief")["effective_status"] == "live"

    clk.t += 1200  # > 900 s TTL and > 300 s requeue_wait_s
    view = reg.get("den-chief")
    assert view["status"] == "live" and view["healthy"] is False and view["effective_status"] == "stale"

    swept = reg.sweep_stale(requeue_wait_s=300)
    assert swept["stale_chiefs"] == ["den-chief"]
    assert swept["requeued"] == [{"chief_id": "den-chief", "card_key": "ORCH-5", "workflow_id": "card-ORCH-5"}]
    assert reg.work_for("den-chief", "ORCH-5")["state"] == "requeued"

    reg.deregister("den-chief", by="chief:den-chief")
    assert reg.get("den-chief")["effective_status"] == "deregistered"
    assert KA.verify_audit_chain(tmp_path / "chiefs/audit.jsonl") is True


def test_handoff_guard_blocks_protected_deletions_and_requires_sha256_handoff(tmp_path):
    c = C.load(env={})
    guard = HF.AgentHandoffGuard.from_config(c, store_dir=tmp_path / "handoffs")

    for bad in ("skills/my-skill/SKILL.md", "orders/rules/RULES-COMMON.md", "docs/adr/ADR-019.md",
                "docs/guardrails/PRD-Details.md", "intentions/orch.md", "handoff.md",
                "logs/transcript.jsonl", "var/orders/brief.md"):
        with pytest.raises(HF.ProtectedArtifactError):
            guard.validate_deletion_target(bad)

    assert guard.validate_deletion_target("var/tmp/scratch-build.log") is True

    with pytest.raises(HF.HandoffError, match="decision|summary|remaining"):
        guard.retire_agent("old-worker", summary="", decisions=[], finished=[], remaining=[])

    rec = guard.retire_agent(
        "old-worker",
        summary="Idle worker retired cleanly",
        decisions=["API-first preserved"],
        finished=["ORCH-1"],
        remaining=["ORCH-5"],
        preserved_paths=["docs/guardrails/PRD-Details.md", "skills/"],
    )
    assert len(rec["sha256"]) == 64 and rec["agent_id"] == "old-worker"
    assert guard.verify_handoff("old-worker")["valid"] is True
