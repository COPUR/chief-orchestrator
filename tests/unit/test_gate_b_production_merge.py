"""RED-first TDD tests for PLT-275: Production Gate B autonomous merge, deploy/revert, and telemetry."""

from __future__ import annotations

import asyncio
import concurrent.futures
import importlib.util
import json
import pathlib

import pytest
from gherkin.parser import Parser
from gherkin.token_scanner import TokenScanner
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE = ROOT / "tests/acceptance/features/plt/208_gate_b_production_merge.feature"


def _load_deploy_telemetry():
    p = ROOT / "deploy/vm/gate_b_telemetry.py"
    spec = importlib.util.spec_from_file_location("gate_b_telemetry", p)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_feature_208_gate_b_production_parses_all_six_scenarios():
    doc = Parser().parse(TokenScanner(FEATURE.read_text(encoding="utf-8")))
    scenarios = [ch["scenario"] for ch in doc["feature"]["children"] if ch.get("scenario")]
    assert len(scenarios) == 6


def test_boot_ensures_gate_b_merge_schedule_and_scans_non_draft_configured_repos(monkeypatch):
    from orchestrator import config as CFG
    from orchestrator import gate_b_prod as GBP

    env_cfg = CFG.gate_b_prod_env({})
    assert env_cfg["mode"] == "production"
    assert env_cfg["paused"] is False
    assert env_cfg["schedule_id"] == "gate-b-merge"
    assert 600 <= env_cfg["interval_s"] <= 900
    assert env_cfg["overlap_policy"] == "SKIP"
    assert env_cfg["namespace"] == "agentops"
    # Default held orchestrator PRs include 146, 147, 148, 152, 149, 153
    for pr_id in (146, 147, 148, 152, 149, 153):
        assert f"COPUR/chief-orchestrator#{pr_id}" in env_cfg["held_prs"]

    created: list[str] = []

    class _FakeClient:
        async def create_schedule(self, sid: str, sched: object):
            if sid in created:
                raise RuntimeError("already exists")
            created.append(sid)

    r1 = asyncio.run(GBP.ensure_gate_b_merge_schedule(_FakeClient(), env_cfg=env_cfg))
    r2 = asyncio.run(GBP.ensure_gate_b_merge_schedule(_FakeClient(), env_cfg=env_cfg))
    assert r1["schedule_id"] == "gate-b-merge" and r2["already_exists"] is True

    repos = GBP.configured_scan_repos(CFG.load())
    assert "COPUR/chief-orchestrator" in repos
    assert "COPUR/daily-ev-news-agent" in repos

    # Non-draft filter
    prs = [
        {"number": 10, "isDraft": True, "head_sha": "a"},
        {"number": 11, "isDraft": False, "head_sha": "b"},
    ]
    assert [p["number"] for p in GBP.filter_scannable_prs(prs)] == [11]


def test_config_pause_pauses_without_dry_run_and_held_prs_never_merge(tmp_path):
    from orchestrator import gate_b_prod as GBP

    ledger = GBP.GateBProductionLedger(tmp_path / "gate-b.jsonl")
    store = GBP.GateBDecisionStore(tmp_path / "decisions.json")

    paused_out = GBP.run_gate_b_production_sweep(
        prs=[{"repo": "COPUR/chief-orchestrator", "pr_number": 200, "head_sha": "abc"}],
        paused=True,
        store=store,
        ledger=ledger,
        head_sha_fetcher=lambda r, n: "abc",
        merger=lambda r, n, s: (_ for _ in ()).throw(AssertionError("must not merge when paused")),
    )
    assert paused_out["mode"] == "paused"
    assert paused_out["results"] == []

    # Held orchestrator PR #146 logs held and never merges
    merges: list[tuple] = []
    held_out = GBP.evaluate_and_merge_pr_prod(
        pr={
            "repo": "COPUR/chief-orchestrator",
            "pr_number": 146,
            "head_sha": "sha146",
            "card_key": "PLT-146",
            "owning_chief": "PLT",
            "author": "bot-a",
        },
        held_prs={"COPUR/chief-orchestrator#146"},
        store=store,
        ledger=ledger,
        head_sha_fetcher=lambda r, n: "sha146",
        merger=lambda r, n, s: merges.append((r, n, s)) or {"merge_sha": s},
    )
    assert held_out["status"] == "held"
    assert "held_pr" in held_out["reasons"]
    assert merges == []
    assert ledger.read_all()[-1]["status"] == "held"


def test_strict_gates_independent_audit_sha_recheck_idempotent_merge_and_rework_escalation(tmp_path):
    from orchestrator import gate_b_prod as GBP

    ledger = GBP.GateBProductionLedger(tmp_path / "gate-b.jsonl")
    store = GBP.GateBDecisionStore(tmp_path / "decisions.json")

    # 1. Missing independent audit + pending CI + low coverage -> blocked + rework escalation
    escalated: list[tuple] = []
    pr_comments: list[tuple] = []
    kaneo_comments: list[tuple] = []
    bad_pr = {
        "repo": "COPUR/MasruFi_Framework",
        "repo_language": "java",
        "pr_number": 211,
        "head_sha": "bad111",
        "card_key": "MSF-40",
        "owning_chief": "MSF",
        "author": "chief-msf",
        "ci_status": "pending",
        "audit": {"marker": False, "sha": "other", "verdict": "PASS", "auditor": "chief-msf", "coverage_ok": True, "integrity_ok": True},
        "coverage_bundle_pct": 82.0,
        "coverage_modules": {"core": 80.0},
        "manifest_intact": False,
        "gherkin_ok": False,
        "java_25_ok": False,
        "dep_adoption_ok": False,
        "open_blockers": 1,
        "mergeable": False,
    }
    res_blk = GBP.evaluate_and_merge_pr_prod(
        pr=bad_pr,
        held_prs=set(),
        store=store,
        ledger=ledger,
        head_sha_fetcher=lambda r, n: "bad111",
        merger=lambda r, n, s: (_ for _ in ()).throw(AssertionError("must not merge")),
        pr_commenter=lambda r, n, b: pr_comments.append((r, n, b)),
        kaneo_commenter=lambda ck, b: kaneo_comments.append((ck, b)),
        rework_escalator=lambda chief, payload: escalated.append((chief, payload)),
    )
    assert res_blk["status"] == "blocked"
    for expected in (
        "ci_pending",
        "independent_audit_missing",
        "coverage_below_85",
        "manifest_broken",
        "gherkin_missing",
        "java_25_required",
        "dep_adoption_missing",
        "open_blockers",
        "not_mergeable",
    ):
        assert expected in res_blk["reasons"], res_blk["reasons"]
    assert len(escalated) == 1 and escalated[0][0] == "MSF"
    assert len(pr_comments) == 1 and len(kaneo_comments) == 1

    # 2. All gates green -> pre-merge SHA recheck -> merge once, second pass idempotent
    merges: list[tuple] = []
    good_pr = {
        "repo": "COPUR/daily-ev-news-agent",
        "repo_language": "typescript",
        "pr_number": 210,
        "head_sha": "aaa111",
        "card_key": "DEN-210",
        "owning_chief": "DEN",
        "author": "chief-den",
        "ci_status": "green",
        "audit": {
            "marker": True,
            "sha": "aaa111",
            "verdict": "PASS",
            "auditor": "independent-auditor",
            "coverage_ok": True,
            "integrity_ok": True,
        },
        "coverage_bundle_pct": 88.5,
        "coverage_modules": {"guardrails": 91.0},
        "manifest_intact": True,
        "gherkin_ok": True,
        "java_25_ok": True,
        "dep_adoption_ok": True,
        "open_blockers": 0,
        "mergeable": True,
    }
    r_ok = GBP.evaluate_and_merge_pr_prod(
        pr=good_pr,
        held_prs=set(),
        store=store,
        ledger=ledger,
        head_sha_fetcher=lambda r, n: "aaa111",
        merger=lambda r, n, s: merges.append((r, n, s)) or {"merge_sha": "merged_aaa111"},
    )
    assert r_ok["status"] == "merged" and r_ok["merge_sha"] == "merged_aaa111"
    r_dup = GBP.evaluate_and_merge_pr_prod(
        pr=good_pr,
        held_prs=set(),
        store=store,
        ledger=ledger,
        head_sha_fetcher=lambda r, n: "aaa111",
        merger=lambda r, n, s: merges.append((r, n, s)) or {"merge_sha": "merged_aaa111"},
    )
    assert r_dup["status"] == "idempotent_replay"
    assert len(merges) == 1

    # 3. Pre-merge SHA drift aborts merge
    r_drift = GBP.evaluate_and_merge_pr_prod(
        pr={**good_pr, "pr_number": 215, "head_sha": "aaa215", "audit": {**good_pr["audit"], "sha": "aaa215"}},
        held_prs=set(),
        store=store,
        ledger=ledger,
        head_sha_fetcher=lambda r, n: "drifted999",
        merger=lambda r, n, s: (_ for _ in ()).throw(AssertionError("must not merge on SHA drift")),
    )
    assert r_drift["status"] == "blocked" and "head_sha_drifted" in r_drift["reasons"]


def test_orchestrator_merge_deploy_restart_health_revert_and_deploy_telemetry(tmp_path):
    from orchestrator import gate_b_prod as GBP

    ledger = GBP.GateBProductionLedger(tmp_path / "gate-b.jsonl")
    store = GBP.GateBDecisionStore(tmp_path / "decisions.json")
    events: list[str] = []
    reverts: list[tuple] = []
    alerts: list[str] = []

    orch_pr = {
        "repo": "COPUR/chief-orchestrator",
        "repo_language": "python",
        "pr_number": 212,
        "head_sha": "bbb222",
        "card_key": "PLT-275",
        "owning_chief": "PLT",
        "author": "chief-plt",
        "ci_status": "green",
        "audit": {
            "marker": True,
            "sha": "bbb222",
            "verdict": "PASS",
            "auditor": "independent-auditor",
            "coverage_ok": True,
            "integrity_ok": True,
        },
        "coverage_bundle_pct": 89.0,
        "coverage_modules": {"gate_b_prod": 90.0},
        "manifest_intact": True,
        "gherkin_ok": True,
        "java_25_ok": True,
        "dep_adoption_ok": True,
        "open_blockers": 0,
        "mergeable": True,
    }
    res = GBP.evaluate_and_merge_pr_prod(
        pr=orch_pr,
        held_prs=set(),
        store=store,
        ledger=ledger,
        head_sha_fetcher=lambda r, n: "bbb222",
        merger=lambda r, n, s: {"merge_sha": "merge_bbb222"},
        deploy_main=lambda sha: events.append(f"deploy:{sha}"),
        restart_workers=lambda: events.append("restart"),
        health_check=lambda: False,
        revert_pr_creator=lambda r, sha, reason: reverts.append((r, sha, reason)) or {"revert_pr": 999},
        alert_sender=lambda msg: alerts.append(msg),
    )
    assert events == ["deploy:merge_bbb222", "restart"]
    assert res["health_ok"] is False and res["revert_pr"] == 999
    assert len(reverts) == 1 and len(alerts) == 1

    # Temporal workflow execution
    async def _run_wf():
        async with await WorkflowEnvironment.start_time_skipping() as env:
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
            async with Worker(
                env.client,
                task_queue="gate-b-test",
                workflows=[GBP.GateBProductionMergeWorkflow],
                activities=[GBP.gate_b_production_sweep_activity],
                activity_executor=ex,
            ):
                out = await env.client.execute_workflow(
                    GBP.GateBProductionMergeWorkflow.run,
                    {"paused": True},
                    id="/plt/gate-b-merge/orchestrator/v01/test-sweep",
                    task_queue="gate-b-test",
                )
                assert out["mode"] == "paused"

    asyncio.run(_run_wf())

    # Deploy telemetry reads mode from log + schedule state (never filename)
    tel = _load_deploy_telemetry()
    ledger.append({"status": "blocked", "mode": "production", "reasons": ["independent_audit_missing"]})
    ledger.append({"status": "held", "mode": "production", "reasons": ["held_pr"]})
    report = tel.render_gate_b_telegram_summary(
        ledger_path=tmp_path / "gate-b.jsonl",
        schedule_paused=False,
        window_label="15m",
    )
    assert "production" in report.lower()
    assert "independent_audit_missing" in report
    assert "held_pr" in report
    paused_report = tel.render_gate_b_telegram_summary(
        ledger_path=tmp_path / "gate-b.jsonl",
        schedule_paused=True,
        window_label="daily",
    )
    assert "paused" in paused_report.lower()


def test_r1_gh_app_helpers_sha_input_builder_audit_parser_and_trusted_auditors(tmp_path):
    from orchestrator import config as CFG
    from orchestrator import gate_b_prod as GBP

    env_cfg = CFG.gate_b_prod_env({})
    assert env_cfg["activity_timeout_s"] > 120
    assert env_cfg["gh_app_bin"]

    # 1. GH App list open non-draft PRs + live SHA + squash merge (--match-head-commit)
    cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], *, timeout: int = 30):
        cmds.append(cmd)
        if "list" in cmd:
            return 0, json.dumps([
                {"number": 10, "isDraft": True, "headRefOid": "d10"},
                {"number": 11, "isDraft": False, "headRefOid": "sha11", "author": {"login": "chief-den"}, "mergeable": "MERGEABLE"},
            ]), ""
        if "view" in cmd:
            return 0, json.dumps({"headRefOid": "sha11"}), ""
        if "merge" in cmd:
            return 0, "merged sha11", ""
        return 0, "", ""

    listed = GBP.gh_list_open_prs("COPUR/daily-ev-news-agent", runner=_fake_run)
    assert [p["number"] for p in listed] == [11]
    assert GBP.gh_fetch_head_sha("COPUR/daily-ev-news-agent", 11, runner=_fake_run) == "sha11"
    mres = GBP.gh_squash_merge("COPUR/daily-ev-news-agent", 11, "sha11", runner=_fake_run)
    assert mres["merge_sha"] == "sha11"
    assert any("--squash" in c and "--match-head-commit" in c and "sha11" in c for c in cmds)

    # 2. GATE-B-AUDIT parser enforces trusted_auditors + non-author/non-chief + exact SHA
    comments = [
        {
            "author": {"login": "untrusted-user"},
            "body": '[GATE-B-AUDIT] {"sha":"sha11","verdict":"PASS","bundle_cov":90.0,"min_module_cov":88.0,"integrity_ok":true,"open_blockers":0}',
        },
        {
            "author": {"login": "independent-auditor"},
            "body": '[GATE-B-AUDIT] {"sha":"sha11","verdict":"PASS","bundle_cov":90.0,"min_module_cov":88.0,"integrity_ok":true,"open_blockers":0}',
        },
    ]
    parsed_bad = GBP.parse_gate_b_audit_comment(
        comments[:1], head_sha="sha11", author="chief-den", owning_chief="DEN", trusted_auditors={"independent-auditor"}
    )
    assert parsed_bad["marker"] is False
    parsed_ok = GBP.parse_gate_b_audit_comment(
        comments, head_sha="sha11", author="chief-den", owning_chief="DEN", trusted_auditors={"independent-auditor"}
    )
    assert parsed_ok["marker"] is True and parsed_ok["auditor"] == "independent-auditor"

    # 3. collect_pr_gate_inputs checks deps vs docs/adoption and missing CI -> pending
    raw_pr = {
        "number": 11,
        "headRefOid": "sha11",
        "author": {"login": "chief-den"},
        "mergeable": "MERGEABLE",
        "files": [{"path": "requirements.txt"}, {"path": "tests/acceptance/features/plt/x.feature"}],
        "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
        "comments": comments,
    }
    inp_no_adopt = GBP.collect_pr_gate_inputs(
        "COPUR/chief-orchestrator", raw_pr, owning_chief="PLT", trusted_auditors={"independent-auditor"}
    )
    assert inp_no_adopt["dep_adoption_ok"] is False
    raw_pr["files"].append({"path": "docs/adoption/new-dep.md"})
    inp_ok = GBP.collect_pr_gate_inputs(
        "COPUR/chief-orchestrator", raw_pr, owning_chief="PLT", trusted_auditors={"independent-auditor"}
    )
    assert inp_ok["dep_adoption_ok"] is True and inp_ok["gherkin_ok"] is True and inp_ok["ci_status"] == "green"


def test_r1_re_eval_blocked_dedupe_comments_held_store_main_ci_revert_window_telemetry_and_boot_retry(tmp_path):
    from orchestrator import gate_b_prod as GBP

    ledger = GBP.GateBProductionLedger(tmp_path / "gate-b.jsonl")
    store = GBP.GateBDecisionStore(tmp_path / "decisions.json")

    # 1. Held PR is stored in decision store AND commented once (deduped on replay)
    held_comments: list[str] = []
    held_pr = {"repo": "COPUR/chief-orchestrator", "pr_number": 146, "head_sha": "h146", "card_key": "PLT-146", "owning_chief": "PLT", "author": "bot"}
    h1 = GBP.evaluate_and_merge_pr_prod(
        pr=held_pr, held_prs={"COPUR/chief-orchestrator#146"}, store=store, ledger=ledger,
        head_sha_fetcher=lambda r, n: "h146", merger=lambda r, n, s: {"merge_sha": s},
        pr_commenter=lambda r, n, b: held_comments.append(b),
    )
    h2 = GBP.evaluate_and_merge_pr_prod(
        pr=held_pr, held_prs={"COPUR/chief-orchestrator#146"}, store=store, ledger=ledger,
        head_sha_fetcher=lambda r, n: "h146", merger=lambda r, n, s: {"merge_sha": s},
        pr_commenter=lambda r, n, b: held_comments.append(b),
    )
    assert h1["status"] == "held" and h2["status"] == "idempotent_replay"
    assert store.get("COPUR/chief-orchestrator", 146, "h146") is not None
    assert len(held_comments) == 1

    # 2. Blocked PR is RE-EVALUATED on next tick (not replayed as blocked), comments deduped while same reasons, and merges once fixed
    blk_comments: list[str] = []
    pr_fixable = {
        "repo": "COPUR/daily-ev-news-agent", "repo_language": "typescript", "pr_number": 220, "head_sha": "sha220",
        "card_key": "DEN-220", "owning_chief": "DEN", "author": "chief-den", "ci_status": "pending",
        "audit": {"marker": True, "sha": "sha220", "verdict": "PASS", "auditor": "independent-auditor", "coverage_ok": True, "integrity_ok": True},
        "coverage_bundle_pct": 90.0, "coverage_modules": {"m": 90.0}, "manifest_intact": True, "gherkin_ok": True,
        "java_25_ok": True, "dep_adoption_ok": True, "open_blockers": 0, "mergeable": True,
    }
    b1 = GBP.evaluate_and_merge_pr_prod(
        pr=pr_fixable, held_prs=set(), store=store, ledger=ledger,
        head_sha_fetcher=lambda r, n: "sha220", merger=lambda r, n, s: {"merge_sha": s},
        pr_commenter=lambda r, n, b: blk_comments.append(b),
    )
    b2 = GBP.evaluate_and_merge_pr_prod(
        pr=pr_fixable, held_prs=set(), store=store, ledger=ledger,
        head_sha_fetcher=lambda r, n: "sha220", merger=lambda r, n, s: {"merge_sha": s},
        pr_commenter=lambda r, n, b: blk_comments.append(b),
    )
    assert b1["status"] == "blocked" and b2["status"] == "blocked"
    assert len(blk_comments) == 1  # deduped identical blocked comment
    pr_fixed = {**pr_fixable, "ci_status": "green"}
    m1 = GBP.evaluate_and_merge_pr_prod(
        pr=pr_fixed, held_prs=set(), store=store, ledger=ledger,
        head_sha_fetcher=lambda r, n: "sha220", merger=lambda r, n, s: {"merge_sha": "m220"},
        pr_commenter=lambda r, n, b: blk_comments.append(b),
    )
    assert m1["status"] == "merged" and m1["merge_sha"] == "m220"

    # 3. Boot schedule ensure retries transient errors
    attempts = {"n": 0}

    class _FlakyClient:
        async def create_schedule(self, sid: str, sched: object):
            attempts["n"] += 1
            if attempts["n"] < 2:
                raise ConnectionError("transient temporal blip")

    r_boot = asyncio.run(GBP.ensure_gate_b_merge_schedule_with_retry(_FlakyClient(), max_attempts=3, backoff_s=0.0))
    assert r_boot["schedule_id"] == "gate-b-merge" and attempts["n"] == 2

    # 4. Windowed telemetry + deploy/vm/status-report/gate_b_status.py
    sr_path = ROOT / "deploy/vm/status-report/gate_b_status.py"
    assert sr_path.is_file()
    spec = importlib.util.spec_from_file_location("gate_b_status", sr_path)
    sr_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sr_mod)
    out_w = sr_mod.render_gate_b_window_status(ledger_path=tmp_path / "gate-b.jsonl", schedule_paused=False, window_minutes=15)
    assert "production" in out_w.lower() and "15m" in out_w
