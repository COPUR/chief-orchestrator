"""Replay determinism tests for ChiefWorkflow + strict Gate B merge guard tests."""

from __future__ import annotations

import asyncio
import gzip
import pathlib

import pytest
from temporalio.client import WorkflowHistory
from temporalio.worker import Replayer

ROOT = pathlib.Path(__file__).resolve().parents[2]
REPLAY_DIR = ROOT / "tests" / "fixtures" / "temporal_replay"


@pytest.mark.parametrize("family", ["den", "opf", "lend", "msf", "con"])
def test_chief_workflow_replayer_all_five_stuck_family_histories(family, monkeypatch):
    from orchestrator import config as cfg_mod
    from orchestrator.workflows import ChiefWorkflow

    base_cfg = cfg_mod.load(ROOT / "config" / "orchestrator.yaml")
    base_cfg["vm_dispatch"] = {
        **(base_cfg.get("vm_dispatch") or {}),
        "enabled": True,
        "families": ["DEN", "OPF", "LEND", "MSF", "CON", "PLT"],
    }
    monkeypatch.setattr(cfg_mod, "cfg", lambda: base_cfg)

    gz_path = REPLAY_DIR / f"chief_{family}.json.gz"
    assert gz_path.is_file(), f"missing replay fixture {gz_path}"
    raw_json = gzip.decompress(gz_path.read_bytes()).decode("utf-8")
    hist = WorkflowHistory.from_json(f"chief-{family.upper()}", raw_json)

    replayer = Replayer(workflows=[ChiefWorkflow])
    asyncio.run(replayer.replay_workflow(hist))


def test_gate_b_never_merges_unmergeable_or_failing_pr_records_debt_and_continues_sweep(tmp_path):
    from orchestrator import debt_escalation as DE
    from orchestrator import gate_b_prod as GBP

    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    ledger = GBP.GateBProductionLedger(tmp_path / "gate-b.jsonl")
    store = GBP.GateBDecisionStore(tmp_path / "decisions.json")
    merges: list[tuple] = []
    p0s: list[dict] = []
    reworks: list[tuple] = []

    pr_unmergeable = {
        "repo": "COPUR/chief-orchestrator",
        "repo_language": "python",
        "pr_number": 175,
        "head_sha": "sha175",
        "card_key": "PLT-276",
        "owning_chief": "PLT",
        "author": "chief-plt",
        "ci_status": "green",
        "audit": {"marker": True, "sha": "sha175", "verdict": "PASS", "auditor": "independent-auditor", "coverage_ok": True, "integrity_ok": True},
        "coverage_bundle_pct": 90.0,
        "coverage_modules": {"m": 90.0},
        "manifest_intact": True,
        "gherkin_ok": True,
        "java_25_ok": True,
        "dep_adoption_ok": True,
        "open_blockers": 0,
        "mergeable": False,
    }
    pr_failing_gates = {
        "repo": "COPUR/daily-ev-news-agent",
        "repo_language": "typescript",
        "pr_number": 310,
        "head_sha": "sha310",
        "card_key": "DEN-310",
        "owning_chief": "DEN",
        "author": "chief-den",
        "ci_status": "failed",
        "audit": {"marker": False, "sha": "", "verdict": "", "auditor": "", "coverage_ok": False, "integrity_ok": False},
        "coverage_bundle_pct": 80.0,
        "coverage_modules": {"m": 78.0},
        "manifest_intact": False,
        "gherkin_ok": False,
        "java_25_ok": True,
        "dep_adoption_ok": False,
        "open_blockers": 1,
        "mergeable": True,
    }
    pr_sec = {
        "repo": "COPUR/daily-ev-news-agent",
        "repo_language": "typescript",
        "pr_number": 311,
        "head_sha": "sha311",
        "card_key": "DEN-311",
        "owning_chief": "DEN",
        "author": "chief-den",
        "ci_status": "green",
        "security_blockers": [{"code": "secrets_detected", "severity": "BLOCKER", "security": True}],
        "audit": {"marker": True, "sha": "sha311", "verdict": "PASS", "auditor": "independent-auditor", "coverage_ok": True, "integrity_ok": True},
        "coverage_bundle_pct": 91.0,
        "coverage_modules": {"m": 91.0},
        "manifest_intact": True,
        "gherkin_ok": True,
        "java_25_ok": True,
        "dep_adoption_ok": True,
        "open_blockers": 0,
        "mergeable": True,
    }
    pr_all_green = {
        "repo": "COPUR/daily-ev-news-agent",
        "repo_language": "typescript",
        "pr_number": 312,
        "head_sha": "sha312",
        "card_key": "DEN-312",
        "owning_chief": "DEN",
        "author": "chief-den",
        "ci_status": "green",
        "audit": {"marker": True, "sha": "sha312", "verdict": "PASS", "auditor": "independent-auditor", "coverage_ok": True, "integrity_ok": True},
        "coverage_bundle_pct": 91.0,
        "coverage_modules": {"m": 91.0},
        "manifest_intact": True,
        "gherkin_ok": True,
        "java_25_ok": True,
        "dep_adoption_ok": True,
        "open_blockers": 0,
        "mergeable": True,
    }

    sweep = GBP.run_gate_b_production_sweep(
        prs=[pr_unmergeable, pr_failing_gates, pr_sec, pr_all_green],
        paused=False,
        store=store,
        ledger=ledger,
        head_sha_fetcher=lambda r, n: f"sha{n}",
        merger=lambda r, n, s: (merges.append((r, n, s)) or {"merge_sha": f"m_{s}"}),
        held_prs=set(),
        debt_store=debt_store,
        p0_router=lambda item: p0s.append(item),
    )
    by_pr = {r["pr_number"]: r for r in sweep["results"]}

    assert by_pr[175]["status"] == "not_mergeable_skipped"
    assert by_pr[175]["allow_main_merge"] is False
    assert by_pr[175]["family_blocked"] is False
    assert len(by_pr[175]["debt_recorded"]) >= 1
    assert all(n != 175 for _, n, _ in merges)

    assert by_pr[310]["status"] == "debt_recorded"
    assert by_pr[310]["allow_main_merge"] is False
    assert by_pr[310]["family_blocked"] is False
    assert len(by_pr[310]["debt_recorded"]) >= 1
    assert all(n != 310 for _, n, _ in merges)

    assert by_pr[311]["status"] == "security_blocked"
    assert by_pr[311]["p0_routed"] is True and len(p0s) == 1
    assert all(n != 311 for _, n, _ in merges)

    assert by_pr[312]["status"] == "merged"
    assert merges == [("COPUR/daily-ev-news-agent", 312, "sha312")]

    pr_race = {**pr_all_green, "pr_number": 313, "head_sha": "sha313", "card_key": "DEN-313", "audit": {**pr_all_green["audit"], "sha": "sha313"}}

    def _conflict_merger(r, n, s):
        raise RuntimeError(f"gh_squash_merge failed for {r}#{n}: Pull request is not mergeable: the merge commit cannot be cleanly created.")

    res_race = GBP.evaluate_and_merge_pr_prod(
        pr=pr_race,
        held_prs=set(),
        store=store,
        ledger=ledger,
        head_sha_fetcher=lambda r, n: "sha313",
        merger=_conflict_merger,
        debt_store=debt_store,
        nonblocking_gates=True,
        rework_escalator=lambda fam, rec: reworks.append((fam, rec)),
    )
    assert res_race["status"] == "not_mergeable_skipped"
    assert res_race["allow_main_merge"] is False
    assert res_race["family_blocked"] is False
    assert len(res_race["debt_recorded"]) >= 1
    assert len(reworks) == 1


def test_routing_table_concrete_models_are_gemini_neon_or_carbon_only_and_t4_is_xhigh():
    from orchestrator import model_routing as MR

    table = MR.load_routing_table(ROOT / "config" / "routing-table.yaml")
    profiles = table.get("profiles") or []
    assert len(profiles) >= 4
    for prof in profiles:
        cm = str(prof.get("concrete_model") or "")
        assert cm.startswith(("gemini-4-neon-", "gemini-4-carbon-")), (
            f"profile {prof.get('tier')}/{prof.get('model')} has disallowed concrete_model={cm!r}"
        )

    t4 = next(p for p in profiles if p.get("tier") == "T4")
    assert t4["model"] == "role-tier-4-max"
    assert t4["concrete_model"] == "gemini-4-neon-xhigh"
    assert t4["effort"] == "xhigh"
    assert t4["supported_efforts"] == ["xhigh"]

    assert MR.resolve_adapter_model("role-tier-4-max", "xhigh", table=table) == "gemini-4-neon-xhigh"
    with pytest.raises(MR.InvalidRoutingAttributeError, match="not supported"):
        MR.resolve_adapter_model("role-tier-4-max", "high", table=table)

    # Non-Gemini concrete model must fail closed
    bad_table = {"profiles": [{"model": "role-tier-4-max", "concrete_model": "claude-opus-5-5-high", "supported_efforts": ["high"]}]}
    with pytest.raises(MR.InvalidRoutingAttributeError, match="gemini-4-"):
        MR.resolve_adapter_model("role-tier-4-max", "high", table=bad_table)

    # Escalated T4 decision must emit gemini-4-neon-xhigh + xhigh
    dec = MR.compute_routing_decision(
        card_key="PLT-999",
        family="PLT",
        role="implementer",
        band="S3",
        risk_flags=[],
        prompt_text="rework with open debt",
        debt_ids=["DEBT-PLT-1"],
        table=table,
    )
    assert dec["tier"] == "T4"
    assert dec["concrete_model"] == "gemini-4-neon-xhigh"
    assert dec["effort"] == "xhigh"

    # agy_dispatch.sh must allow xhigh and reject non-Gemini models
    disp_txt = (ROOT / "deploy" / "vm" / "agy_dispatch.sh").read_text(encoding="utf-8")
    assert "low|medium|high|xhigh" in disp_txt
    assert "gemini-4-neon-*|gemini-4-carbon-*" in disp_txt
