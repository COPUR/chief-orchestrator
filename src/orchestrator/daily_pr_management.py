"""Daily cross-repo PR management across all 8 product-family repos (PLT-163 / UC-PLT-61 / PLT-FS-12 / PLT-F94).

Schedule: daily-cross-repo-pr-management (namespace agentops, queue chief-plt, cron '0 7 * * *', Asia/Dubai, overlap SKIP, paused by default).
WorkflowIdPattern: /plt/daily-pr-management/cross-family-pr-governance/mvp-1/multi-repo-pr-triage/v01/<activity>
"""
from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
from typing import Any, Callable

from temporalio import activity, workflow
from temporalio.client import (
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
    ScheduleState,
)

from .mask import mask

SCHEDULE_ID = "daily-cross-repo-pr-management"
CRON_EXPR = "0 7 * * *"
TIMEZONE = "Asia/Dubai"
TASK_QUEUE = "chief-plt"
TRIAGE_MODEL = "gemini-4-carbon-high"
TRIAGE_EFFORT = "high"
VALID_EFFORTS = frozenset({"low", "medium", "high"})
TRIAGE_SKILLS = (
    "ci-cd-and-devops",
    "software-engineering-practices",
    "devops-handbook-learning-and-security",
    "product-team-protocol",
)

EIGHT_REPOS: dict[str, dict[str, str]] = {
    "den": {"family": "DEN", "repo": "COPUR/daily-ev-news-agent", "queue": "chief-den"},
    "con": {"family": "CON", "repo": "COPUR/EV_PnC_Consent_decision", "queue": "chief-con"},
    "opf": {"family": "OPF", "repo": "COPUR/OPF_Agentive_Platform_V4", "queue": "chief-opf"},
    "msf": {"family": "MSF", "repo": "COPUR/MasruFi_Framework", "queue": "chief-msf"},
    "lend": {"family": "LEND", "repo": "COPUR/enhanced-loan-management", "queue": "chief-lend"},
    "cbdc": {"family": "CBDC", "repo": "COPUR/enterprise-loan-management-system", "queue": "chief-cbdc"},
    "plt": {"family": "PLT", "repo": "COPUR/n8n-mcp", "queue": "chief-plt"},
    "chief-orchestrator": {"family": "PLT", "repo": "COPUR/chief-orchestrator", "queue": "chief-plt"},
}


def build_triage_command(prompt: str, *, model: str = TRIAGE_MODEL, effort: str = TRIAGE_EFFORT) -> list[str]:
    """Build agy triage command with validated model and effort (fail closed on invalid values)."""
    if not model or not str(model).strip():
        raise ValueError("triage model must be non-empty")
    eff = str(effort or "").strip().lower()
    if eff not in VALID_EFFORTS:
        raise ValueError(f"invalid triage effort {effort!r}; must be one of {sorted(VALID_EFFORTS)}")
    return ["agy", "-p", str(prompt), "--model", str(model).strip(), "--effort", eff, "--mode", "plan"]


class DailyPrActionStore:
    """Idempotency store keyed by (run_date, repo, pr_number, head_sha, action_kind)."""

    def __init__(self, path: str | pathlib.Path):
        self.path = pathlib.Path(os.path.expanduser(str(path)))

    @staticmethod
    def key(run_date: str, repo: str, pr_number: int, head_sha: str, action_kind: str) -> str:
        return f"{run_date}|{repo}#{int(pr_number)}@{head_sha}|{action_kind}"

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def seen(self, run_date: str, repo: str, pr_number: int, head_sha: str, action_kind: str) -> bool:
        return self.key(run_date, repo, pr_number, head_sha, action_kind) in self._load()

    def mark(self, run_date: str, repo: str, pr_number: int, head_sha: str, action_kind: str, meta: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = self._load()
        data[self.key(run_date, repo, pr_number, head_sha, action_kind)] = meta
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)


def _classify_pr(pr: dict[str, Any]) -> str:
    if pr.get("duplicate_or_stale"):
        return "close_stale_or_duplicate"
    if pr.get("info_comment"):
        return "answer_review_comment"
    if pr.get("code_change_requested"):
        return "route_fix_to_chief"
    ci_ok = bool(pr.get("ci_ok"))
    bundle_cov = float(pr.get("bundle_cov") or 0.0)
    min_mod_cov = float(pr.get("min_mod_cov") or 0.0)
    manifest_ok = bool(pr.get("manifest_ok"))
    mergeable = bool(pr.get("mergeable"))
    if ci_ok and bundle_cov >= 85.0 and min_mod_cov >= 85.0 and manifest_ok and mergeable:
        return "gate_b_handoff"
    return "route_fix_to_chief"


def run_daily_pr_sweep(
    *,
    run_date: str,
    prs: list[dict[str, Any]],
    store: DailyPrActionStore | None = None,
    chief_router: Callable[[str, dict[str, Any]], Any] | None = None,
    pr_replier: Callable[[str, int, str], Any] | None = None,
    pr_closer: Callable[[str, int, str], Any] | None = None,
    gate_b_handoff: Callable[[dict[str, Any]], Any] | None = None,
    kaneo_updater: Callable[[str, str], Any] | None = None,
    orch_summarizer: Callable[[str], Any] | None = None,
    telegram_sender: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Execute one daily PR triage sweep across all 8 product-family repos."""
    actions: list[dict[str, Any]] = []
    for pr in prs:
        slug = str(pr.get("slug") or "")
        repo_meta = EIGHT_REPOS.get(slug) or {"family": "PLT", "repo": str(pr.get("repo") or ""), "queue": "chief-plt"}
        repo = str(pr.get("repo") or repo_meta["repo"])
        pr_num = int(pr["pr_number"])
        sha = str(pr.get("head_sha") or "")
        card_key = str(pr.get("card_key") or "")
        fam = repo_meta["family"]
        kind = _classify_pr(pr)

        if store is not None and store.seen(run_date, repo, pr_num, sha, kind):
            continue

        if kind == "close_stale_or_duplicate":
            msg = mask(f"[DAILY-PR] Closing duplicate/stale PR #{pr_num} ({repo}): {pr.get('close_reason', 'policy')}")
            if pr_closer is not None:
                pr_closer(repo, pr_num, msg)
        elif kind == "answer_review_comment":
            msg = mask(f"[DAILY-PR] Evidence reply on PR #{pr_num} ({repo}): {pr.get('info_comment', '')}")
            if pr_replier is not None:
                pr_replier(repo, pr_num, msg)
        elif kind == "gate_b_handoff":
            msg = mask(f"[DAILY-PR] Handing PR #{pr_num} ({repo}@{sha}) to GateBAutoMergeWorkflow (all gates green)")
            if gate_b_handoff is not None:
                gate_b_handoff({**pr, "repo": repo, "family": fam})
        else:
            msg = mask(f"[DAILY-PR] Routing fix/rebase order for PR #{pr_num} ({repo}@{sha}) to {repo_meta['queue']}")
            if chief_router is not None:
                chief_router(repo_meta["queue"], {"card_key": card_key, "repo": repo, "pr_number": pr_num, "head_sha": sha})

        if kaneo_updater is not None and card_key:
            kaneo_updater(card_key, msg)
        if store is not None:
            store.mark(run_date, repo, pr_num, sha, kind, {"card_key": card_key, "family": fam})
        actions.append({"repo": repo, "pr_number": pr_num, "head_sha": sha, "action_kind": kind, "family": fam})

    summary = mask(f"[DAILY-PR {run_date}] repos={len(EIGHT_REPOS)} actions={len(actions)}")
    if orch_summarizer is not None:
        orch_summarizer(summary)
    if actions and telegram_sender is not None:
        telegram_sender(summary)

    return {"run_date": run_date, "repos_configured": len(EIGHT_REPOS), "actions_taken": len(actions), "actions": actions}


async def ensure_daily_pr_schedule(client, *, paused: bool = True) -> str:
    """Register daily-cross-repo-pr-management Temporal Schedule (paused by default until EL enables)."""
    sched = Schedule(
        action=ScheduleActionStartWorkflow(
            DailyCrossRepoPrManagementWorkflow.run,
            {"run_date": "", "prs": []},
            id=f"{SCHEDULE_ID}-run",
            task_queue=TASK_QUEUE,
        ),
        spec=ScheduleSpec(cron_expressions=[CRON_EXPR], time_zone_name=TIMEZONE),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
        state=ScheduleState(paused=paused, note="PLT-163 / UC-PLT-61 daily cross-repo PR management"),
    )
    await client.create_schedule(SCHEDULE_ID, sched)
    return "created"


@activity.defn
def run_daily_pr_sweep_activity(inp: dict[str, Any]) -> dict[str, Any]:
    return run_daily_pr_sweep(
        run_date=str(inp.get("run_date") or dt.date.today().isoformat()),
        prs=list(inp.get("prs") or []),
    )


@workflow.defn
class DailyCrossRepoPrManagementWorkflow:
    @workflow.run
    async def run(self, inp: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            run_daily_pr_sweep_activity,
            inp,
            start_to_close_timeout=dt.timedelta(minutes=15),
        )
