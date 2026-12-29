import asyncio
import json
from pathlib import Path

import pytest


def _setup(tmp_path, monkeypatch, responses):
    from orchestrator import debt_escalation as DE
    from orchestrator import gate_a_automation as GA

    debt = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    monkeypatch.setattr(DE, "open_debt_store", lambda *a, **k: debt)
    feature = tmp_path / "f.feature"
    feature.write_text("Feature: x\n")
    draft = GA.CardDraft(
        card_key="DEN-137", family="DEN", target_repo="COPUR/daily-ev-news-agent",
        order_sha256="a" * 64, feature_path=str(feature), aidlc_required=False,
        aidlc_evidence_present=False, dependencies=[], done_dependencies=[],
    )
    roles = GA.RolesConfig(
        drafter=GA.RoleModelConfig("agy", "Gemini Carbon (Medium)", "medium"),
        gate_a_checker=GA.RoleModelConfig("agy", "Gemini Neon (High)", "high"),
        subagent_worker=GA.RoleModelConfig("agy", "Gemini Carbon (High)", "high"),
    )
    calls = []
    queue = list(responses)

    class Adapter:
        def run_checklist(self, role, d):
            calls.append(("check", role.model, role.effort))
            return list(queue.pop(0) if len(queue) > 1 else queue[0])

        def remediate_gap(self, role, d, gap):
            calls.append(("remediate", role.model, role.effort))
            return False

    reg = GA.AdapterRegistry()
    reg.register("agy", Adapter())
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}")
    inp = GA.GateAChecklistInput(draft=draft, roles=roles, approvals_path=str(approvals))
    inp.nonblocking = True

    async def no_sleep(_):
        return None

    monkeypatch.setattr(GA, "_infra_backoff_sleep", no_sleep, raising=False)
    return GA, inp, reg, approvals, debt, calls


def test_findings_are_recorded_as_debt_and_card_proceeds(tmp_path, monkeypatch):
    GA, inp, reg, approvals, debt, calls = _setup(tmp_path, monkeypatch, [["generic gherkin steps"]])
    res = asyncio.run(GA.execute_gate_a(inp, registry=reg))
    assert res["status"] == "APPROVED"
    assert res["debt_ids"]
    assert json.loads(approvals.read_text())["DEN-137"]["approved_by"] == "orchestrator-gate-a"
    rows = debt.open_debt_for(family="DEN")
    assert len(rows) == 1 and "generic gherkin steps" in rows[0]["finding"]


@pytest.mark.parametrize("failure", ["provider_invalid_json", "provider_timeout", "provider_exit_1"])
def test_provider_failure_retries_then_escalates_without_blocked_verdict(tmp_path, monkeypatch, failure):
    GA, inp, reg, approvals, debt, calls = _setup(tmp_path, monkeypatch, [[failure], [failure], []])
    res = asyncio.run(GA.execute_gate_a(inp, registry=reg))
    assert res["status"] == "APPROVED"
    checks = [c for c in calls if c[0] == "check"]
    assert len(checks) == 3
    assert checks[-1][1:] == ("gemini-4-neon-xhigh", "xhigh")
    assert not [c for c in calls if c[0] == "remediate"]
    assert [x["classification"] for x in res["infra_failures"]] == ["infra", "infra"]


def test_exhausted_provider_failure_becomes_infra_debt_and_keeps_card_moving(tmp_path, monkeypatch):
    GA, inp, reg, approvals, debt, calls = _setup(tmp_path, monkeypatch, [["provider_exit_1"]])
    res = asyncio.run(GA.execute_gate_a(inp, registry=reg))
    assert res["status"] == "APPROVED_WITH_DEBT" or (
        res["status"] == "APPROVED" and res.get("infra_unreviewed") is True
    )
    rows = debt.open_debt_for(family="DEN")
    assert rows and all("infra" in r["finding"] for r in rows)
    assert "DEN-137" in json.loads(approvals.read_text())


def test_wrong_repository_is_still_not_approved(tmp_path, monkeypatch):
    GA, inp, reg, approvals, debt, calls = _setup(tmp_path, monkeypatch, [["invalid_target_repo"]])
    res = asyncio.run(GA.execute_gate_a(inp, registry=reg))
    assert res["status"] != "APPROVED"
    assert "DEN-137" not in json.loads(approvals.read_text())
