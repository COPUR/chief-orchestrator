"""Red-first TDD unit and Temporal time-skipping tests for PLT-754.

Trace: PLT-754 / UC-PLT-754 / PLT-FS-754 / PLT-F-754
Gherkin: features/daily_cross_repo_pr_management_scored.feature
"""

from __future__ import annotations

import ast
import asyncio
from datetime import datetime, timedelta, timezone
import json
import pathlib
import re
from typing import Any

import pytest
from temporalio.client import ScheduleOverlapPolicy
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from orchestrator import config as CFG
from orchestrator import debt_escalation as DE
from orchestrator import model_routing as MR

ROOT = pathlib.Path(__file__).resolve().parents[2]
FEATURE_PATH = ROOT / "features" / "daily_cross_repo_pr_management_scored.feature"
MODULE_PATH = ROOT / "src" / "orchestrator" / "daily_pr_management.py"


class _FakeVisibilityStore:
    def __init__(self) -> None:
        self._data: dict[str, dict[str, Any]] = {}

    def put(self, key: str, value: dict[str, Any]) -> None:
        self._data[str(key).strip().upper()] = dict(value)

    def get(self, key: str) -> dict[str, Any] | None:
        rec = self._data.get(str(key).strip().upper())
        return dict(rec) if rec is not None else None


class _FakeScheduleClient:
    def __init__(self) -> None:
        self.created: dict[str, Any] = {}

    async def create_schedule(self, schedule_id: str, schedule: Any) -> None:
        if schedule_id in self.created:
            raise RuntimeError(f"Schedule {schedule_id} already exists")
        self.created[schedule_id] = schedule


def test_plt_754_gherkin_feature_parses_with_traceability():
    from gherkin.parser import Parser

    assert FEATURE_PATH.is_file(), "PLT-754 Gherkin feature missing"
    doc = Parser().parse(FEATURE_PATH.read_text(encoding="utf-8"))
    feat = doc["feature"]
    tags = {t["name"] for t in feat["tags"]}
    assert {"@PLT-754", "@UC-PLT-754", "@PLT-FS-754", "@PLT-F-754"} <= tags
    names = [c["scenario"]["name"] for c in feat["children"] if "scenario" in c]
    assert "Daily schedule triages enabled repos without fixed models" in names
    assert "Merge-ready PRs hand off to Gate B" in names
    assert "Failing or conflicting PRs record debt and route rework" in names


def test_daily_pr_management_single_loader_config_defaults_and_validation():
    defaults = CFG.daily_pr_management_env({})
    assert defaults["schedule_id"] == "daily-cross-repo-pr-management"
    assert defaults["cron_expression"] == "0 7 * * *"
    assert defaults["time_zone"] == "UTC"
    assert defaults["overlap_policy"] == "SKIP"
    assert defaults["task_queue"] == "chief-plt"
    assert defaults["stale_days"] == 14
    assert defaults["paused"] is False

    custom = CFG.daily_pr_management_env(
        {
            "DAILY_PR_SCHEDULE_ID": "daily-pr-custom",
            "DAILY_PR_CRON": "30 6 * * *",
            "DAILY_PR_STALE_DAYS": "21",
            "DAILY_PR_PAUSED": "true",
            "DAILY_PR_ACTIVITY_TIMEOUT_S": "450",
        }
    )
    assert custom["schedule_id"] == "daily-pr-custom"
    assert custom["cron_expression"] == "30 6 * * *"
    assert custom["stale_days"] == 21
    assert custom["paused"] is True
    assert custom["activity_timeout_s"] == 450

    with pytest.raises(CFG.ConfigError):
        CFG.daily_pr_management_env({"DAILY_PR_OVERLAP_POLICY": "ALLOW_ALL"})
    with pytest.raises(CFG.ConfigError):
        CFG.daily_pr_management_env({"DAILY_PR_STALE_DAYS": "0"})
    with pytest.raises(CFG.ConfigError):
        CFG.daily_pr_management_env({"DAILY_PR_CRON": "bad-cron"})
    with pytest.raises(CFG.ConfigError):
        CFG.daily_pr_management_env({"DAILY_PR_ACTIVITY_TIMEOUT_S": "5"})


def test_ensure_daily_pr_schedule_idempotent_with_skip_overlap_and_cron():
    from orchestrator import daily_pr_management as DPM

    client = _FakeScheduleClient()
    env_cfg = CFG.daily_pr_management_env({"DAILY_PR_CRON": "0 7 * * *", "DAILY_PR_TIMEZONE": "UTC"})
    first = asyncio.run(DPM.ensure_daily_pr_schedule(client, env_cfg=env_cfg))
    second = asyncio.run(DPM.ensure_daily_pr_schedule(client, env_cfg=env_cfg))

    assert first["already_exists"] is False
    assert second["already_exists"] is True
    assert first["schedule_id"] == "daily-cross-repo-pr-management"
    assert first["overlap_policy"] == "SKIP"
    assert len(client.created) == 1
    sched = client.created["daily-cross-repo-pr-management"]
    assert sched.policy.overlap == ScheduleOverlapPolicy.SKIP
    assert sched.action.task_queue == "chief-plt"
    assert sched.spec.cron_expressions == ["0 7 * * *"]


def test_classify_open_prs_covers_all_five_categories_and_skips_drafts():
    from orchestrator import daily_pr_management as DPM

    now = datetime(2026, 12, 31, 7, 0, 0, tzinfo=timezone.utc)
    recent_iso = (now - timedelta(days=2)).isoformat()
    stale_iso = (now - timedelta(days=20)).isoformat()

    merge_ready = DPM.classify_open_pr(
        {
            "repo": "COPUR/SmartDock",
            "number": 10,
            "headRefOid": "sha-merge-ready",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "updatedAt": recent_iso,
            "author": {"login": "linux-agent-host-pilot[bot]"},
            "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
        },
        now_utc=now,
        stale_days=14,
    )
    assert merge_ready["category"] == "merge-ready"

    rebase_needed = DPM.classify_open_pr(
        {
            "repo": "COPUR/SmartDock",
            "number": 11,
            "headRefOid": "sha-conflict",
            "mergeable": "CONFLICTING",
            "mergeStateStatus": "DIRTY",
            "updatedAt": recent_iso,
            "author": {"login": "linux-agent-host-pilot[bot]"},
            "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
        },
        now_utc=now,
        stale_days=14,
    )
    assert rebase_needed["category"] == "rebase-needed"

    ci_failing = DPM.classify_open_pr(
        {
            "repo": "COPUR/chief-orchestrator",
            "number": 210,
            "headRefOid": "sha-red-ci",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "UNSTABLE",
            "updatedAt": recent_iso,
            "author": {"login": "linux-agent-host-pilot[bot]"},
            "statusCheckRollup": [{"conclusion": "FAILURE", "status": "COMPLETED"}],
        },
        now_utc=now,
        stale_days=14,
    )
    assert ci_failing["category"] == "ci-failing"

    stale = DPM.classify_open_pr(
        {
            "repo": "COPUR/MasruFi_Framework",
            "number": 44,
            "headRefOid": "sha-stale",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "updatedAt": stale_iso,
            "author": {"login": "linux-agent-host-pilot[bot]"},
            "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
        },
        now_utc=now,
        stale_days=14,
    )
    assert stale["category"] == "stale"

    dependabot = DPM.classify_open_pr(
        {
            "repo": "COPUR/EV_PNC_infra-modules",
            "number": 35,
            "headRefOid": "sha-dep",
            "headRefName": "dependabot/npm_and_yarn/foo-1.2.3",
            "mergeable": "MERGEABLE",
            "updatedAt": recent_iso,
            "author": {"login": "dependabot[bot]"},
            "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
        },
        now_utc=now,
        stale_days=14,
    )
    assert dependabot["category"] == "dependabot"

    filtered = DPM.filter_open_prs(
        [
            {"number": 1, "isDraft": True},
            {"number": 2, "isDraft": False},
        ]
    )
    assert [p["number"] for p in filtered] == [2]


def test_merge_ready_prs_hand_off_to_gate_b_without_duplicate_dispatch_and_record_ledger(tmp_path):
    from orchestrator import daily_pr_management as DPM

    handoff_store = DPM.DailyPrHandoffStore(tmp_path / "handoffs.json")
    ledger = DPM.DailyPrTriageLedger(tmp_path / "triage.jsonl")
    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    vis_store = _FakeVisibilityStore()
    econ_ledger = MR.AgentEconomicsLedger(tmp_path / "econ.jsonl")

    queued: list[dict[str, Any]] = []
    now = datetime(2026, 12, 31, 7, 0, 0, tzinfo=timezone.utc)
    recent_iso = (now - timedelta(hours=3)).isoformat()
    prs = [
        {
            "repo": "COPUR/SmartDock",
            "family": "PLT",
            "owning_chief": "PLT",
            "number": 10,
            "headRefOid": "sha-green-10",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "updatedAt": recent_iso,
            "author": {"login": "linux-agent-host-pilot[bot]"},
            "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
        }
    ]

    first = DPM.triage_pr_batch(
        prs,
        now_utc=now,
        stale_days=14,
        handoff_store=handoff_store,
        ledger=ledger,
        debt_store=debt_store,
        visibility_store=vis_store,
        economics_ledger=econ_ledger,
        gate_b_enqueue_fn=queued.append,
    )
    second = DPM.triage_pr_batch(
        prs,
        now_utc=now,
        stale_days=14,
        handoff_store=handoff_store,
        ledger=ledger,
        debt_store=debt_store,
        visibility_store=vis_store,
        economics_ledger=econ_ledger,
        gate_b_enqueue_fn=queued.append,
    )

    assert len(queued) == 1
    assert first["gate_b_handoffs"] == 1
    assert first["duplicate_handoffs_skipped"] == 0
    assert second["gate_b_handoffs"] == 0
    assert second["duplicate_handoffs_skipped"] == 1
    entries = ledger.read_all()
    assert any(e.get("action") == "gate_b_handoff" and e.get("head_sha") == "sha-green-10" for e in entries)


def test_failing_conflicting_stale_and_dependabot_prs_record_debt_and_route_via_scored_gemini_router(tmp_path):
    from orchestrator import daily_pr_management as DPM

    handoff_store = DPM.DailyPrHandoffStore(tmp_path / "handoffs.json")
    ledger = DPM.DailyPrTriageLedger(tmp_path / "triage.jsonl")
    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    vis_store = _FakeVisibilityStore()
    econ_ledger = MR.AgentEconomicsLedger(tmp_path / "econ.jsonl")

    rework_orders: list[dict[str, Any]] = []
    now = datetime(2026, 12, 31, 7, 0, 0, tzinfo=timezone.utc)
    recent_iso = (now - timedelta(hours=6)).isoformat()
    stale_iso = (now - timedelta(days=30)).isoformat()

    prs = [
        {
            "repo": "COPUR/chief-orchestrator",
            "family": "PLT",
            "owning_chief": "PLT",
            "number": 210,
            "title": "fix(plt-745): mask bridge errors",
            "headRefOid": "sha-ci-fail",
            "mergeable": "MERGEABLE",
            "updatedAt": recent_iso,
            "author": {"login": "linux-agent-host-pilot[bot]"},
            "statusCheckRollup": [{"conclusion": "FAILURE", "status": "COMPLETED"}],
        },
        {
            "repo": "COPUR/SmartDock",
            "family": "PLT",
            "owning_chief": "PLT",
            "number": 12,
            "title": "feat(smd-22): conflict pr",
            "headRefOid": "sha-conflict",
            "mergeable": "CONFLICTING",
            "mergeStateStatus": "DIRTY",
            "updatedAt": recent_iso,
            "author": {"login": "linux-agent-host-pilot[bot]"},
            "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
        },
        {
            "repo": "COPUR/MasruFi_Framework",
            "family": "MSF",
            "owning_chief": "MSF",
            "number": 55,
            "title": "feat(msf-99): old pr",
            "headRefOid": "sha-stale",
            "mergeable": "MERGEABLE",
            "updatedAt": stale_iso,
            "author": {"login": "linux-agent-host-pilot[bot]"},
            "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
        },
        {
            "repo": "COPUR/EV_PNC_infra-modules",
            "family": "PLT",
            "owning_chief": "PLT",
            "number": 41,
            "title": "chore(deps): bump foo",
            "headRefOid": "sha-dep",
            "headRefName": "dependabot/terraform/foo",
            "mergeable": "MERGEABLE",
            "updatedAt": recent_iso,
            "author": {"login": "dependabot[bot]"},
            "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
        },
    ]

    res = DPM.triage_pr_batch(
        prs,
        now_utc=now,
        stale_days=14,
        handoff_store=handoff_store,
        ledger=ledger,
        debt_store=debt_store,
        visibility_store=vis_store,
        economics_ledger=econ_ledger,
        rework_dispatch_fn=rework_orders.append,
    )

    assert res["counts"]["ci-failing"] == 1
    assert res["counts"]["rebase-needed"] == 1
    assert res["counts"]["stale"] == 1
    assert res["counts"]["dependabot"] == 1
    assert len(res["debt_ids"]) == 4
    assert len(rework_orders) == 4
    for order in rework_orders:
        assert order["concrete_model"].startswith(("gemini-4-neon-", "gemini-4-carbon-"))
        assert order["effort"] in ("low", "medium", "high", "xhigh")
        assert order["routing_tier"] in ("T1", "T2", "T3", "T4")
        assert order["debt_ids"]

    summary = DPM.format_daily_pr_summary(res)
    assert len(summary) <= 600
    assert "ci-failing=1" in summary
    assert "rebase-needed=1" in summary


def test_temporal_workflow_time_skipping_end_to_end_and_nonblocking_repo_error_isolation(tmp_path):
    from orchestrator import daily_pr_management as DPM

    handoff_store = DPM.DailyPrHandoffStore(tmp_path / "handoffs.json")
    ledger = DPM.DailyPrTriageLedger(tmp_path / "triage.jsonl")
    debt_store = DE.DebtLedgerStore(tmp_path / "debt.jsonl")
    vis_store = _FakeVisibilityStore()
    econ_ledger = MR.AgentEconomicsLedger(tmp_path / "econ.jsonl")
    queued: list[dict[str, Any]] = []
    rework: list[dict[str, Any]] = []

    now = datetime(2026, 12, 31, 7, 0, 0, tzinfo=timezone.utc)
    recent_iso = (now - timedelta(hours=1)).isoformat()

    def _fake_pr_fetcher(repo: str) -> list[dict[str, Any]]:
        if repo == "COPUR/broken-repo":
            raise RuntimeError("transient github 502")
        if repo == "COPUR/SmartDock":
            return [
                {
                    "number": 10,
                    "headRefOid": "sha-ok-10",
                    "mergeable": "MERGEABLE",
                    "mergeStateStatus": "CLEAN",
                    "updatedAt": recent_iso,
                    "author": {"login": "linux-agent-host-pilot[bot]"},
                    "statusCheckRollup": [{"conclusion": "SUCCESS", "status": "COMPLETED"}],
                }
            ]
        return [
            {
                "number": 211,
                "headRefOid": "sha-fail-211",
                "mergeable": "CONFLICTING",
                "mergeStateStatus": "DIRTY",
                "updatedAt": recent_iso,
                "author": {"login": "linux-agent-host-pilot[bot]"},
                "statusCheckRollup": [{"conclusion": "FAILURE", "status": "COMPLETED"}],
            }
        ]

    DPM.set_daily_pr_runtime_hooks(
        pr_fetcher=_fake_pr_fetcher,
        handoff_store=handoff_store,
        ledger=ledger,
        debt_store=debt_store,
        visibility_store=vis_store,
        economics_ledger=econ_ledger,
        gate_b_enqueue_fn=queued.append,
        rework_dispatch_fn=rework.append,
    )

    async def _run() -> dict[str, Any]:
        async with await WorkflowEnvironment.start_time_skipping() as env:
            async with Worker(
                env.client,
                task_queue="chief-plt",
                workflows=[DPM.DailyCrossRepoPrManagementWorkflow],
                activities=[
                    DPM.snapshot_enabled_repos_prs_activity,
                    DPM.triage_and_route_prs_activity,
                ],
            ):
                handle = await env.client.start_workflow(
                    DPM.DailyCrossRepoPrManagementWorkflow.run,
                    {
                        "repos": [
                            {"repo": "COPUR/SmartDock", "chief": "PLT", "queue": "chief-plt"},
                            {"repo": "COPUR/broken-repo", "chief": "CON", "queue": "chief-con"},
                            {"repo": "COPUR/chief-orchestrator", "chief": "PLT", "queue": "chief-plt"},
                        ],
                        "stale_days": 14,
                    },
                    id="/plt/cross-repo-pr-triage/daily-pr-management/mvp1/scored-triage/v01/test-run",
                    task_queue="chief-plt",
                )
                result = await handle.result()
                queried = await handle.query(DPM.DailyCrossRepoPrManagementWorkflow.status)
                assert queried["status"] == "completed"
                return result

    try:
        out = asyncio.run(_run())
    finally:
        DPM.clear_daily_pr_runtime_hooks()

    assert out["status"] == "completed"
    assert out["repos_scanned"] == 3
    assert len(out["repo_errors"]) == 1
    assert out["gate_b_handoffs"] == 1
    assert len(queued) == 1
    assert len(rework) == 1
    assert rework[0]["concrete_model"].startswith(("gemini-4-neon-", "gemini-4-carbon-"))
    assert out["summary"]


def test_static_hygiene_no_fixed_model_no_default_effort_no_redis_no_direct_env():
    assert MODULE_PATH.is_file(), "daily_pr_management.py missing"
    src = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)

    # Zero Redis imports
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "redis" not in imported

    # No fixed Gemini model literals or hardcoded effort defaults
    assert not re.search(r"gemini-4-(?:neon|carbon)-(?:low|medium|high|xhigh)", src)
    assert not re.search(r"--model\s+gemini-", src)
    assert not re.search(r"os\.environ|os\.getenv", src)


def test_enabled_pr_repos_pending_classification_and_store_resilience(tmp_path):
    from orchestrator import daily_pr_management as DPM

    repos = DPM.enabled_pr_repos(
        {
            "repos": [
                {"repo": "COPUR/SmartDock", "chief": "PLT", "enabled": True},
                {"repo": "COPUR/DisabledRepo", "chief": "CON", "enabled": False},
                {"repo": "COPUR/SmartDock", "chief": "PLT", "enabled": True},
                {"repo": "COPUR/MasruFi_Framework", "chief": "MSF", "enabled": True},
            ]
        }
    )
    names = [r["repo"] for r in repos]
    assert names == ["COPUR/chief-orchestrator", "COPUR/SmartDock", "COPUR/MasruFi_Framework"]

    now = datetime(2026, 12, 31, 7, 0, 0, tzinfo=timezone.utc)
    pending = DPM.classify_open_pr(
        {
            "repo": "COPUR/SmartDock",
            "number": 15,
            "headRefOid": "sha-pend",
            "mergeable": "MERGEABLE",
            "updatedAt": (now - timedelta(minutes=10)).isoformat(),
            "statusCheckRollup": [{"status": "IN_PROGRESS", "conclusion": ""}],
        },
        now_utc=now,
    )
    assert pending["category"] == "pending"
    assert pending["card_key"] == "PLT-PR-15"

    # Corrupt store files fail safely without crashing
    bad_store = tmp_path / "bad_handoffs.json"
    bad_store.write_text("{corrupt", encoding="utf-8")
    hs = DPM.DailyPrHandoffStore(bad_store)
    assert hs.seen("COPUR/SmartDock", 1, "sha1") is False
    assert hs.record("COPUR/SmartDock", 1, "sha1", {"ok": True}) is True
    assert hs.seen("COPUR/SmartDock", 1, "sha1") is True

    bad_ledger = tmp_path / "bad_ledger.jsonl"
    bad_ledger.write_text("{bad json\n" + json.dumps({"action": "ok"}) + "\n", encoding="utf-8")
    lg = DPM.DailyPrTriageLedger(bad_ledger)
    assert lg.read_all() == [{"action": "ok"}]


def test_default_pr_fetcher_and_schedule_non_duplicate_error_propagation(monkeypatch):
    import subprocess
    from orchestrator import daily_pr_management as DPM

    class _Proc:
        def __init__(self, rc: int, stdout: str = "", stderr: str = "") -> None:
            self.returncode = rc
            self.stdout = stdout
            self.stderr = stderr

    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: _Proc(0, '[{"number": 7}]'))
    assert DPM._default_fetch_repo_prs("COPUR/SmartDock", gh_app_bin="gh-app") == [{"number": 7}]

    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: _Proc(1, stderr="auth error"))
    with pytest.raises(RuntimeError):
        DPM._default_fetch_repo_prs("COPUR/SmartDock", gh_app_bin="gh-app")

    class _FailingClient:
        async def create_schedule(self, schedule_id: str, schedule: Any) -> None:
            raise RuntimeError("connection refused")

    with pytest.raises(RuntimeError, match="connection refused"):
        asyncio.run(DPM.ensure_daily_pr_schedule(_FailingClient(), env_cfg=CFG.daily_pr_management_env({})))

