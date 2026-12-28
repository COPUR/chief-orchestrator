"""Production Gate B autonomous merge, post-merge deploy/revert, and Temporal schedule (PLT-275).

Schedule: gate-b-merge (namespace agentops, 10-15m, overlap SKIP).
WorkflowIdPattern: /plt/gate-b-merge/orchestrator/v01/{activity}
Production is the only active mode (config paused=True -> paused, never dry-run).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import pathlib
from typing import Any, Callable, Mapping

from temporalio import activity, workflow

with workflow.unsafe.imports_passed_through():
    from temporalio.client import (
        Schedule,
        ScheduleActionStartWorkflow,
        ScheduleIntervalSpec,
        ScheduleOverlapPolicy,
        SchedulePolicy,
        ScheduleSpec,
        ScheduleState,
    )
    from . import config as _cfg_mod
    from .gate_b import GateBDecisionStore
    from .mask import mask as _mask

ORCHESTRATOR_REPO = "COPUR/chief-orchestrator"
WORKFLOW_ID_PATTERN = "/plt/gate-b-merge/orchestrator/v01/{activity}"
_GATE_B_HOOKS: dict[str, Any] = {}


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class GateBProductionLedger:
    """Append-only JSONL ledger for Gate B production decisions (merged/blocked/held/error)."""

    def __init__(self, path: str | pathlib.Path) -> None:
        self.path = pathlib.Path(path)

    def append(self, record: Mapping[str, Any]) -> dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        safe = dict(record)
        safe.setdefault("timestamp_utc", _now_utc())
        line = _mask(json.dumps(safe, sort_keys=True))
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        return safe

    def read_all(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        out: list[dict[str, Any]] = []
        for ln in self.path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                try:
                    out.append(json.loads(ln))
                except json.JSONDecodeError:
                    continue
        return out


def configured_scan_repos(cfg_data: Mapping[str, Any]) -> list[str]:
    """Return all enabled family repos from config plus COPUR/chief-orchestrator."""
    repos: list[str] = [ORCHESTRATOR_REPO]
    for entry in cfg_data.get("repos") or []:
        if isinstance(entry, Mapping) and entry.get("enabled", True):
            r = str(entry.get("repo") or "").strip()
            if r and r not in repos:
                repos.append(r)
    return repos


def filter_scannable_prs(prs: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Exclude draft PRs from Gate B scanning."""
    return [dict(p) for p in prs if not bool(p.get("isDraft") or p.get("draft"))]


async def ensure_gate_b_merge_schedule(client: Any, *, env_cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Idempotently ensure Temporal Schedule 'gate-b-merge' (agentops, 10-15m, SKIP)."""
    cfg = dict(env_cfg) if env_cfg is not None else _cfg_mod.gate_b_prod_env()
    sid = str(cfg["schedule_id"])
    iv = int(cfg["interval_s"])
    paused = bool(cfg.get("paused", False))
    sched = Schedule(
        action=ScheduleActionStartWorkflow(
            GateBProductionMergeWorkflow.run,
            {"paused": paused},
            id=WORKFLOW_ID_PATTERN.format(activity=sid),
            task_queue="chief-plt",
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(seconds=iv))]),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
        state=ScheduleState(paused=paused),
    )
    try:
        await client.create_schedule(sid, sched)
        return {"schedule_id": sid, "interval_s": iv, "overlap_policy": "SKIP", "already_exists": False}
    except Exception as exc:
        if "already exists" in str(exc).lower():
            return {"schedule_id": sid, "interval_s": iv, "overlap_policy": "SKIP", "already_exists": True}
        raise


def _check_independent_audit(pr: Mapping[str, Any]) -> tuple[bool, str]:
    audit = pr.get("audit")
    if not isinstance(audit, Mapping) or not bool(audit.get("marker")):
        return False, "independent_audit_missing"
    head_sha = str(pr.get("head_sha") or "").strip()
    if str(audit.get("sha") or "").strip() != head_sha:
        return False, "independent_audit_missing"
    auditor = str(audit.get("auditor") or "").strip().lower()
    author = str(pr.get("author") or "").strip().lower()
    chief = str(pr.get("owning_chief") or "").strip().lower()
    if not auditor or auditor == author or (chief and auditor in (chief, f"chief-{chief}")):
        return False, "independent_audit_self_review"
    verdict = str(audit.get("verdict") or "").strip().upper()
    if verdict not in ("PASS", "APPROVED") or not bool(audit.get("coverage_ok")) or not bool(audit.get("integrity_ok")):
        return False, "independent_audit_failed"
    return True, "ok"


def evaluate_pr_gates(pr: Mapping[str, Any]) -> tuple[dict[str, bool], list[str]]:
    """Evaluate all mandatory Gate B production checks on the exact head SHA."""
    reasons: list[str] = []
    ci_st = str(pr.get("ci_status") or "").strip().lower()
    ci_ok = ci_st == "green"
    if not ci_ok:
        reasons.append("ci_pending" if ci_st in ("pending", "in_progress", "queued", "") else "ci_failed")

    audit_ok, audit_reason = _check_independent_audit(pr)
    if not audit_ok:
        reasons.append(audit_reason)

    bundle_cov = float(pr.get("coverage_bundle_pct") or 0.0)
    mod_covs = pr.get("coverage_modules") or {}
    cov_ok = bundle_cov >= 85.0 and all(float(v) >= 85.0 for v in mod_covs.values())
    if not cov_ok:
        reasons.append("coverage_below_85")

    manifest_ok = bool(pr.get("manifest_intact"))
    if not manifest_ok:
        reasons.append("manifest_broken")

    gherkin_ok = bool(pr.get("gherkin_ok"))
    if not gherkin_ok:
        reasons.append("gherkin_missing")

    repo_lang = str(pr.get("repo_language") or "python").strip().lower()
    java_ok = True if repo_lang != "java" else bool(pr.get("java_25_ok"))
    if not java_ok:
        reasons.append("java_25_required")

    dep_ok = bool(pr.get("dep_adoption_ok"))
    if not dep_ok:
        reasons.append("dep_adoption_missing")

    blockers_ok = int(pr.get("open_blockers") or 0) == 0
    if not blockers_ok:
        reasons.append("open_blockers")

    mergeable_ok = bool(pr.get("mergeable"))
    if not mergeable_ok:
        reasons.append("not_mergeable")

    gates = {
        "ci_green": ci_ok,
        "independent_audit": audit_ok,
        "coverage_85": cov_ok,
        "manifest_intact": manifest_ok,
        "gherkin": gherkin_ok,
        "java_25": java_ok,
        "dep_adoption": dep_ok,
        "zero_blockers": blockers_ok,
        "mergeable": mergeable_ok,
    }
    return gates, reasons


def evaluate_and_merge_pr_prod(
    *,
    pr: Mapping[str, Any],
    held_prs: set[str],
    store: GateBDecisionStore,
    ledger: GateBProductionLedger,
    head_sha_fetcher: Callable[[str, int], str],
    merger: Callable[[str, int, str], dict[str, Any]],
    pr_commenter: Callable[[str, int, str], Any] | None = None,
    kaneo_commenter: Callable[[str, str], Any] | None = None,
    rework_escalator: Callable[[str, dict[str, Any]], Any] | None = None,
    deploy_main: Callable[[str], Any] | None = None,
    restart_workers: Callable[[], Any] | None = None,
    health_check: Callable[[], bool] | None = None,
    revert_pr_creator: Callable[[str, str, str], dict[str, Any]] | None = None,
    alert_sender: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Evaluate a single PR in production mode, merge via GitHub App iff all gates pass, log everywhere."""
    repo = str(pr.get("repo") or "").strip()
    pr_num = int(pr.get("pr_number") or 0)
    head_sha = str(pr.get("head_sha") or "").strip()
    card_key = str(pr.get("card_key") or "").strip()
    owning_chief = str(pr.get("owning_chief") or "PLT").strip().upper()
    pr_ref = f"{repo}#{pr_num}"

    existing = store.get(repo, pr_num, head_sha)
    if existing is not None:
        return {**existing, "status": "idempotent_replay"}

    if pr_ref in held_prs:
        rec = {
            "status": "held",
            "mode": "production",
            "repo": repo,
            "pr_number": pr_num,
            "card_key": card_key,
            "head_sha": head_sha,
            "gates": {},
            "reasons": ["held_pr"],
        }
        ledger.append(rec)
        return rec

    gates, reasons = evaluate_pr_gates(pr)
    if reasons:
        rec = {
            "status": "blocked",
            "mode": "production",
            "repo": repo,
            "pr_number": pr_num,
            "card_key": card_key,
            "head_sha": head_sha,
            "gates": gates,
            "reasons": reasons,
        }
        store.put(repo, pr_num, head_sha, rec)
        ledger.append(rec)
        msg = _mask(f"[GATE-B BLOCKED] repo={repo} pr=#{pr_num} sha={head_sha} reasons={reasons}")
        if pr_commenter is not None:
            pr_commenter(repo, pr_num, msg)
        if kaneo_commenter is not None and card_key:
            kaneo_commenter(card_key, msg)
        if rework_escalator is not None:
            rework_escalator(owning_chief, rec)
        return rec

    live_sha = head_sha_fetcher(repo, pr_num)
    if live_sha != head_sha:
        rec = {
            "status": "blocked",
            "mode": "production",
            "repo": repo,
            "pr_number": pr_num,
            "card_key": card_key,
            "head_sha": head_sha,
            "live_sha": live_sha,
            "gates": gates,
            "reasons": ["head_sha_drifted"],
        }
        ledger.append(rec)
        return rec

    merge_res = merger(repo, pr_num, head_sha)
    merge_sha = str((merge_res or {}).get("merge_sha") or head_sha)
    rec: dict[str, Any] = {
        "status": "merged",
        "mode": "production",
        "repo": repo,
        "pr_number": pr_num,
        "card_key": card_key,
        "head_sha": head_sha,
        "merge_sha": merge_sha,
        "gates": gates,
        "reasons": [],
    }
    if repo == ORCHESTRATOR_REPO:
        if deploy_main is not None:
            deploy_main(merge_sha)
        if restart_workers is not None:
            restart_workers()
        if health_check is not None:
            healthy = bool(health_check())
            rec["health_ok"] = healthy
            if not healthy:
                reason = f"post_merge_health_failed:{merge_sha}"
                if revert_pr_creator is not None:
                    rev = revert_pr_creator(repo, merge_sha, reason)
                    rec["revert_pr"] = (rev or {}).get("revert_pr")
                if alert_sender is not None:
                    alert_sender(_mask(f"[GATE-B REVERT] {repo} merge_sha={merge_sha} reason={reason}"))

    store.put(repo, pr_num, head_sha, rec)
    ledger.append(rec)
    msg = _mask(f"[GATE-B MERGED] repo={repo} pr=#{pr_num} sha={head_sha} merge_sha={merge_sha}")
    if pr_commenter is not None:
        pr_commenter(repo, pr_num, msg)
    if kaneo_commenter is not None and card_key:
        kaneo_commenter(card_key, msg)
    return rec


def run_gate_b_production_sweep(
    *,
    prs: list[Mapping[str, Any]],
    paused: bool,
    store: GateBDecisionStore,
    ledger: GateBProductionLedger,
    head_sha_fetcher: Callable[[str, int], str],
    merger: Callable[[str, int, str], dict[str, Any]],
    held_prs: set[str] | None = None,
) -> dict[str, Any]:
    """Run one production Gate B sweep; paused=True exits with mode='paused' (never dry-run)."""
    if paused:
        return {"mode": "paused", "results": []}
    holds = held_prs if held_prs is not None else _cfg_mod.gate_b_prod_env()["held_prs"]
    results = [
        evaluate_and_merge_pr_prod(
            pr=pr,
            held_prs=holds,
            store=store,
            ledger=ledger,
            head_sha_fetcher=head_sha_fetcher,
            merger=merger,
        )
        for pr in filter_scannable_prs(prs)
    ]
    return {"mode": "production", "results": results}


@activity.defn(name="gate_b_production_sweep_activity")
def gate_b_production_sweep_activity(payload: dict[str, Any]) -> dict[str, Any]:
    env_cfg = _cfg_mod.gate_b_prod_env()
    paused = bool(payload.get("paused", env_cfg["paused"]))
    if paused:
        return {"mode": "paused", "results": []}
    store = GateBDecisionStore(env_cfg["decision_store_path"])
    ledger = GateBProductionLedger(env_cfg["ledger_path"])
    prs = list(payload.get("prs") or [])
    fetcher = _GATE_B_HOOKS.get("head_sha_fetcher") or (lambda r, n: "")
    merger = _GATE_B_HOOKS.get("merger") or (lambda r, n, s: {"merge_sha": s})
    return run_gate_b_production_sweep(
        prs=prs,
        paused=False,
        store=store,
        ledger=ledger,
        head_sha_fetcher=fetcher,
        merger=merger,
        held_prs=env_cfg["held_prs"],
    )


@workflow.defn(name="GateBProductionMergeWorkflow")
class GateBProductionMergeWorkflow:
    """Native Temporal production Gate B merge workflow on /plt/gate-b-merge/orchestrator/v01/{activity}."""

    @workflow.run
    async def run(self, cfg: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            "gate_b_production_sweep_activity",
            cfg,
            start_to_close_timeout=timedelta(seconds=120),
        )
