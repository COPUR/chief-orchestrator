"""Native Temporal Schedule for daily cross-repo PR management with scored Gemini routing (PLT-754).

Trace: UC-PLT-754 / PLT-FS-754 / PLT-F-754
Gherkin: features/daily_cross_repo_pr_management_scored.feature

Replaces superseded PRs #47 and #49:
- Scans all enabled repositories from the single config loader plus COPUR/chief-orchestrator.
- Classifies open non-draft PRs: merge-ready, rebase-needed, ci-failing, stale, dependabot, pending.
- Hands merge-ready PRs to production Gate B idempotently per (repo, pr_number, head_sha) and records ledger entries.
- Routes rework dispatches strictly through model_routing.compute_routing_decision (scored Gemini neon/carbon only;
  no fixed model and no default effort anywhere).
- Records non-blocking debt in DebtLedgerStore and emits a concise anonymous masked summary.
- Zero new runtime dependencies, zero Redis, zero direct env reads outside config.py.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import pathlib
import re
import subprocess
from typing import Any, Callable, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from temporalio.client import (
        Schedule,
        ScheduleActionStartWorkflow,
        ScheduleOverlapPolicy,
        SchedulePolicy,
        ScheduleSpec,
        ScheduleState,
    )
    from . import config as _cfg_mod
    from . import debt_escalation as _de
    from . import model_routing as _mr
    from .mask import mask as _mask

_LOGGER = logging.getLogger("orchestrator.daily_pr_management")

ORCHESTRATOR_REPO = "COPUR/chief-orchestrator"
WORKFLOW_ID_PATTERN = "/plt/cross-repo-pr-triage/daily-pr-management/mvp1/scored-triage/v01/{activity}"
MAX_SUMMARY_CHARS = 600
PR_CATEGORIES: tuple[str, ...] = ("merge-ready", "rebase-needed", "ci-failing", "stale", "dependabot", "pending")

_FAILING_CONCLUSIONS = frozenset(
    {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "ERROR", "STARTUP_FAILURE", "STALE"}
)
_PASSING_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_PENDING_STATUSES = frozenset({"QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED"})
_CARD_KEY_RE = re.compile(r"\b([A-Z]{2,6}-\d+)\b")

_ACTIVITY_RETRY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=30),
    non_retryable_error_types=["ValueError", "ConfigError"],
)

_RUNTIME_HOOKS: dict[str, Any] = {}


def set_daily_pr_runtime_hooks(**hooks: Any) -> dict[str, Any]:
    for key, val in hooks.items():
        if val is not None:
            _RUNTIME_HOOKS[key] = val
    return dict(_RUNTIME_HOOKS)


def clear_daily_pr_runtime_hooks() -> None:
    _RUNTIME_HOOKS.clear()


def _safe_heartbeat(detail: str) -> None:
    try:
        activity.heartbeat(detail)
    except RuntimeError:
        pass


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso_utc(raw: str | None) -> datetime | None:
    val = str(raw or "").strip()
    if not val:
        return None
    if val.endswith("Z"):
        val = val[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(val)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def enabled_pr_repos(cfg_data: Mapping[str, Any]) -> list[dict[str, str]]:
    """Return all enabled repositories from single-loader config plus COPUR/chief-orchestrator."""
    seen: set[str] = set()
    out: list[dict[str, str]] = []

    def _add(repo: str, chief: str, queue: str) -> None:
        r = str(repo or "").strip()
        if not r or r in seen:
            return
        seen.add(r)
        ch = str(chief or "PLT").strip().upper() or "PLT"
        q = str(queue or f"chief-{ch.lower()}").strip()
        out.append({"repo": r, "chief": ch, "queue": q})

    _add(ORCHESTRATOR_REPO, "PLT", "chief-plt")
    for entry in cfg_data.get("repos") or []:
        if isinstance(entry, Mapping) and entry.get("enabled", True):
            chief = str(entry.get("chief") or "PLT").strip().upper()
            queue = str(entry.get("queue") or f"chief-{chief.lower()}").strip()
            _add(str(entry.get("repo") or ""), chief, queue)
    return out


def filter_open_prs(prs: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Exclude draft PRs from automated daily triage."""
    return [dict(p) for p in prs if not bool(p.get("isDraft") or p.get("draft"))]


def _extract_ci_status(raw_pr: Mapping[str, Any]) -> str:
    explicit = str(raw_pr.get("ci_status") or "").strip().lower()
    checks = list(raw_pr.get("statusCheckRollup") or [])
    if not checks:
        return explicit if explicit in ("green", "failed", "pending") else "pending"
    has_pending = False
    for ch in checks:
        status = str(ch.get("status") or "").strip().upper()
        concl = str(ch.get("conclusion") or "").strip().upper()
        if concl in _FAILING_CONCLUSIONS:
            return "failed"
        if status in _PENDING_STATUSES or not concl:
            has_pending = True
    if has_pending:
        return "pending"
    if all(str(ch.get("conclusion") or "").strip().upper() in _PASSING_CONCLUSIONS for ch in checks):
        return "green"
    return "failed"


def _extract_card_key(raw_pr: Mapping[str, Any], *, family: str, pr_number: int) -> str:
    explicit = str(raw_pr.get("card_key") or "").strip().upper()
    if explicit:
        return explicit
    for field in (raw_pr.get("title"), raw_pr.get("headRefName")):
        m = _CARD_KEY_RE.search(str(field or "").upper())
        if m:
            return m.group(1)
    return f"{family}-PR-{pr_number}"


def classify_open_pr(
    raw_pr: Mapping[str, Any],
    *,
    now_utc: datetime | None = None,
    stale_days: int = 14,
) -> dict[str, Any]:
    """Classify a single open PR into merge-ready, rebase-needed, ci-failing, stale, dependabot, or pending."""
    now = now_utc or _now_utc()
    repo = str(raw_pr.get("repo") or "").strip()
    pr_number = int(raw_pr.get("number") or raw_pr.get("pr_number") or 0)
    head_sha = str(raw_pr.get("headRefOid") or raw_pr.get("head_sha") or "").strip()
    head_ref = str(raw_pr.get("headRefName") or raw_pr.get("head_ref") or "").strip()
    raw_auth = raw_pr.get("author")
    author = str(raw_auth.get("login") if isinstance(raw_auth, Mapping) else raw_auth or "").strip()
    family = str(raw_pr.get("family") or raw_pr.get("owning_chief") or "PLT").strip().upper() or "PLT"
    owning_chief = str(raw_pr.get("owning_chief") or family).strip().upper() or "PLT"
    card_key = _extract_card_key(raw_pr, family=family, pr_number=pr_number)

    mergeable_state = str(raw_pr.get("mergeable") or "").strip().upper()
    merge_state_status = str(raw_pr.get("mergeStateStatus") or "").strip().upper()
    ci_status = _extract_ci_status(raw_pr)

    author_l = author.lower()
    is_dependabot = author_l in ("dependabot[bot]", "app/dependabot", "dependabot") or head_ref.lower().startswith(
        "dependabot/"
    )
    updated_dt = _parse_iso_utc(raw_pr.get("updatedAt") or raw_pr.get("updated_at"))
    is_stale = bool(updated_dt is not None and (now - updated_dt) >= timedelta(days=int(stale_days)))
    needs_rebase = mergeable_state == "CONFLICTING" or merge_state_status in ("DIRTY", "BEHIND")

    reasons: list[str] = []
    if is_dependabot:
        category = "dependabot"
        reasons.append("dependabot_pr")
    elif needs_rebase:
        category = "rebase-needed"
        reasons.append("merge_conflict_or_behind")
    elif ci_status == "failed":
        category = "ci-failing"
        reasons.append("ci_failed")
    elif is_stale:
        category = "stale"
        reasons.append(f"inactive_over_{int(stale_days)}d")
    elif mergeable_state == "MERGEABLE" and ci_status == "green":
        category = "merge-ready"
        reasons.append("clean_and_green")
    else:
        category = "pending"
        reasons.append("checks_or_mergeability_pending")

    return {
        "repo": repo,
        "pr_number": pr_number,
        "head_sha": head_sha,
        "head_ref": head_ref,
        "category": category,
        "reasons": reasons,
        "owning_chief": owning_chief,
        "family": family,
        "card_key": card_key,
        "author": author,
        "is_dependabot": is_dependabot,
        "is_stale": is_stale,
        "ci_status": ci_status,
        "mergeable": mergeable_state == "MERGEABLE",
    }


class DailyPrHandoffStore:
    """Idempotent JSON store preventing duplicate Gate B handoffs for the same (repo, pr_number, head_sha)."""

    def __init__(self, path: str | pathlib.Path) -> None:
        self.path = pathlib.Path(path)

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            return {}

    def _save(self, data: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(_mask(json.dumps(dict(data), indent=2, sort_keys=True)) + "\n", encoding="utf-8")

    @staticmethod
    def key_for(repo: str, pr_number: int, head_sha: str) -> str:
        return f"{repo}#{pr_number}@{head_sha}"

    def seen(self, repo: str, pr_number: int, head_sha: str) -> bool:
        return self.key_for(repo, pr_number, head_sha) in self._load()

    def record(self, repo: str, pr_number: int, head_sha: str, meta: Mapping[str, Any]) -> bool:
        data = self._load()
        key = self.key_for(repo, pr_number, head_sha)
        if key in data:
            return False
        data[key] = dict(meta)
        self._save(data)
        return True


class DailyPrTriageLedger:
    """Append-only masked JSONL ledger recording Gate B handoffs, scored rework dispatches, and run summaries."""

    def __init__(self, path: str | pathlib.Path) -> None:
        self.path = pathlib.Path(path)

    def append(self, record: Mapping[str, Any]) -> dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        safe = dict(record)
        safe.setdefault("timestamp_utc", _now_utc().isoformat(timespec="seconds"))
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(_mask(json.dumps(safe, sort_keys=True)) + "\n")
        return safe

    def read_all(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        out: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        out.append(obj)
                except json.JSONDecodeError:
                    continue
        return out


def _band_and_risk_for_category(category: str) -> tuple[str, list[str], str, str]:
    if category == "ci-failing":
        return "S2", ["ci_failure"], "daily_pr_triage:ci_failing", "major"
    if category == "rebase-needed":
        return "S2", ["merge_conflict"], "daily_pr_triage:rebase_needed", "major"
    if category == "dependabot":
        return "S1", ["dependency_upgrade"], "daily_pr_triage:dependabot_review", "minor"
    return "S1", ["stale_pr"], "daily_pr_triage:stale_pr", "minor"


def score_rework_dispatch(
    classified: Mapping[str, Any],
    *,
    debt_ids: list[str],
    visibility_store: Any,
    economics_ledger: _mr.AgentEconomicsLedger,
    routing_table_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Compute a scored Gemini neon/carbon routing decision for a rework PR (no fixed model, no default effort)."""
    category = str(classified["category"])
    band, risk_flags, _finding, _sev = _band_and_risk_for_category(category)
    decision = _mr.compute_routing_decision(
        card_key=str(classified["card_key"]),
        family=str(classified["family"]),
        role="implementer",
        band=band,
        risk_flags=risk_flags,
        prompt_text=f"daily_pr_triage:{classified['repo']}#{classified['pr_number']}:{category}",
        debt_ids=list(debt_ids),
        routing_table_path=routing_table_path,
        visibility_store=visibility_store,
        ledger=economics_ledger,
    )
    valid = _mr.validate_routing_decision(decision)
    concrete = _mr.resolve_adapter_model(valid["model"], valid["effort"], routing_table_path=routing_table_path)
    return {
        "card_key": str(classified["card_key"]),
        "family": str(classified["family"]),
        "owning_chief": str(classified["owning_chief"]),
        "repo": str(classified["repo"]),
        "pr_number": int(classified["pr_number"]),
        "head_sha": str(classified["head_sha"]),
        "category": category,
        "routing_tier": str(valid["tier"]),
        "model": str(valid["model"]),
        "concrete_model": concrete,
        "effort": str(valid["effort"]),
        "thinking_mode": str(valid["thinking_mode"]),
        "thinking_budget": int(valid["thinking_budget"]),
        "rationale": str(valid["rationale"]),
        "debt_ids": list(debt_ids),
    }


def format_daily_pr_summary(result: Mapping[str, Any]) -> str:
    """Emit a concise, strictly anonymous, masked summary of the daily cross-repo PR triage run."""
    counts = result.get("counts") or {}
    parts = [
        f"Daily PR Triage: repos={result.get('repos_scanned', 0)}",
        f"merge-ready={counts.get('merge-ready', 0)}",
        f"rebase-needed={counts.get('rebase-needed', 0)}",
        f"ci-failing={counts.get('ci-failing', 0)}",
        f"stale={counts.get('stale', 0)}",
        f"dependabot={counts.get('dependabot', 0)}",
        f"handoffs={result.get('gate_b_handoffs', 0)}",
        f"rework={result.get('rework_dispatched', 0)}",
        f"debt={len(result.get('debt_ids') or [])}",
    ]
    errors = result.get("repo_errors") or []
    if errors:
        parts.append(f"repo_errors={len(errors)}")
    return _mask(" | ".join(parts))[:MAX_SUMMARY_CHARS]


def triage_pr_batch(
    raw_prs: list[Mapping[str, Any]],
    *,
    now_utc: datetime | None = None,
    stale_days: int = 14,
    handoff_store: DailyPrHandoffStore,
    ledger: DailyPrTriageLedger,
    debt_store: _de.DebtLedgerStore,
    visibility_store: Any,
    economics_ledger: _mr.AgentEconomicsLedger,
    routing_table_path: str | pathlib.Path | None = None,
    gate_b_enqueue_fn: Callable[[dict[str, Any]], Any] | None = None,
    rework_dispatch_fn: Callable[[dict[str, Any]], Any] | None = None,
    repos_scanned: int | None = None,
    repo_errors: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Classify open PRs, hand off merge-ready PRs to Gate B idempotently, record debt, and route scored rework."""
    counts = {cat: 0 for cat in PR_CATEGORIES}
    gate_b_handoffs = 0
    duplicate_handoffs_skipped = 0
    rework_orders: list[dict[str, Any]] = []
    debt_ids: list[str] = []

    for raw_pr in filter_open_prs(raw_prs):
        classified = classify_open_pr(raw_pr, now_utc=now_utc, stale_days=stale_days)
        cat = classified["category"]
        counts[cat] += 1

        if cat == "merge-ready":
            payload = {
                "action": "gate_b_handoff",
                "repo": classified["repo"],
                "pr_number": classified["pr_number"],
                "head_sha": classified["head_sha"],
                "card_key": classified["card_key"],
                "owning_chief": classified["owning_chief"],
            }
            if handoff_store.record(classified["repo"], classified["pr_number"], classified["head_sha"], payload):
                if gate_b_enqueue_fn is not None:
                    gate_b_enqueue_fn(payload)
                ledger.append(payload)
                gate_b_handoffs += 1
            else:
                duplicate_handoffs_skipped += 1
            continue

        if cat in ("ci-failing", "rebase-needed", "stale", "dependabot"):
            _band, _flags, finding, severity = _band_and_risk_for_category(cat)
            debt_rec = debt_store.record_debt(
                family=classified["family"],
                repo=classified["repo"],
                card_key=classified["card_key"],
                gate="daily_pr_triage",
                finding=finding,
                severity=severity,
                src_ref=f"{classified['repo']}#{classified['pr_number']}",
            )
            did = str(debt_rec["debt_id"])
            debt_ids.append(did)
            order = score_rework_dispatch(
                classified,
                debt_ids=[did],
                visibility_store=visibility_store,
                economics_ledger=economics_ledger,
                routing_table_path=routing_table_path,
            )
            rework_orders.append(order)
            if rework_dispatch_fn is not None:
                rework_dispatch_fn(order)
            ledger.append(
                {
                    "action": "rework_routed",
                    "repo": order["repo"],
                    "pr_number": order["pr_number"],
                    "head_sha": order["head_sha"],
                    "category": cat,
                    "routing_tier": order["routing_tier"],
                    "concrete_model": order["concrete_model"],
                    "effort": order["effort"],
                    "debt_id": did,
                }
            )

    errs = list(repo_errors or [])
    result: dict[str, Any] = {
        "status": "completed",
        "repos_scanned": int(repos_scanned) if repos_scanned is not None else len({p.get("repo") for p in raw_prs}),
        "repo_errors": errs,
        "counts": counts,
        "gate_b_handoffs": gate_b_handoffs,
        "duplicate_handoffs_skipped": duplicate_handoffs_skipped,
        "rework_dispatched": len(rework_orders),
        "rework_orders": rework_orders,
        "debt_ids": debt_ids,
    }
    result["summary"] = format_daily_pr_summary(result)
    ledger.append({"action": "daily_summary", "summary": result["summary"], "counts": counts})
    return result


def _default_fetch_repo_prs(repo: str, *, gh_app_bin: str) -> list[dict[str, Any]]:
    cmd = [
        gh_app_bin,
        "pr",
        "list",
        "--repo",
        repo,
        "--state",
        "open",
        "--limit",
        "50",
        "--json",
        "number,title,headRefOid,headRefName,isDraft,mergeable,mergeStateStatus,updatedAt,author,statusCheckRollup",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    if proc.returncode != 0:
        raise RuntimeError(_mask(proc.stderr.strip()[-200:] or f"gh-app exited {proc.returncode}"))
    data = json.loads(proc.stdout or "[]")
    return data if isinstance(data, list) else []


@activity.defn
async def snapshot_enabled_repos_prs_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Snapshot open PRs across all enabled repositories without failing the run if one repo errors."""
    env_cfg = _cfg_mod.daily_pr_management_env()
    repos = list(payload.get("repos") or enabled_pr_repos(_cfg_mod.load()))
    fetcher = _RUNTIME_HOOKS.get("pr_fetcher")
    prs: list[dict[str, Any]] = []
    repo_errors: list[dict[str, Any]] = []

    for entry in repos:
        repo_name = str(entry.get("repo") or "").strip()
        chief = str(entry.get("chief") or "PLT").strip().upper()
        _safe_heartbeat(f"snapshot:{repo_name}")
        try:
            items = fetcher(repo_name) if fetcher is not None else _default_fetch_repo_prs(repo_name, gh_app_bin=env_cfg["gh_app_bin"])
            for item in items:
                enriched = dict(item)
                enriched.setdefault("repo", repo_name)
                enriched.setdefault("owning_chief", chief)
                enriched.setdefault("family", chief)
                prs.append(enriched)
        except Exception as exc:
            repo_errors.append({"repo": repo_name, "error": _mask(f"{type(exc).__name__}: {exc}")})

    return {
        "repos_scanned": len(repos),
        "prs": prs,
        "repo_errors": repo_errors,
    }


class _InMemoryVisibilityStore:
    def __init__(self) -> None:
        self._data: dict[str, dict[str, Any]] = {}

    def put(self, key: str, value: dict[str, Any]) -> None:
        self._data[str(key).strip().upper()] = dict(value)

    def get(self, key: str) -> dict[str, Any] | None:
        rec = self._data.get(str(key).strip().upper())
        return dict(rec) if rec is not None else None


@activity.defn
async def triage_and_route_prs_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Run classification, idempotent Gate B handoff, non-blocking debt recording, and scored Gemini rework routing."""
    env_cfg = _cfg_mod.daily_pr_management_env()
    mr_cfg = _cfg_mod.model_routing_env()
    _safe_heartbeat("triage:start")

    handoff_store = _RUNTIME_HOOKS.get("handoff_store") or DailyPrHandoffStore(env_cfg["handoff_store_path"])
    ledger = _RUNTIME_HOOKS.get("ledger") or DailyPrTriageLedger(env_cfg["ledger_path"])
    debt_store = _RUNTIME_HOOKS.get("debt_store") or _de.DebtLedgerStore(pathlib.Path(env_cfg["ledger_path"]).with_name("debt.jsonl"))
    vis_store = _RUNTIME_HOOKS.get("visibility_store") or _InMemoryVisibilityStore()
    econ_ledger = _RUNTIME_HOOKS.get("economics_ledger") or _mr.AgentEconomicsLedger(mr_cfg["ledger_path"])
    now_dt = _parse_iso_utc(payload.get("now_utc")) or _now_utc()
    stale_days = int(payload.get("stale_days") or env_cfg["stale_days"])

    return triage_pr_batch(
        list(payload.get("prs") or []),
        now_utc=now_dt,
        stale_days=stale_days,
        handoff_store=handoff_store,
        ledger=ledger,
        debt_store=debt_store,
        visibility_store=vis_store,
        economics_ledger=econ_ledger,
        routing_table_path=payload.get("routing_table_path"),
        gate_b_enqueue_fn=_RUNTIME_HOOKS.get("gate_b_enqueue_fn"),
        rework_dispatch_fn=_RUNTIME_HOOKS.get("rework_dispatch_fn"),
        repos_scanned=int(payload.get("repos_scanned") or 0),
        repo_errors=list(payload.get("repo_errors") or []),
    )


@workflow.defn
class DailyCrossRepoPrManagementWorkflow:
    """Deterministic Temporal workflow for daily cross-repo PR triage with scored Gemini routing."""

    def __init__(self) -> None:
        self._state: dict[str, Any] = {"status": "initialized"}

    @workflow.query
    def status(self) -> dict[str, Any]:
        return dict(self._state)

    @workflow.run
    async def run(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = dict(params or {})
        timeout_s = max(30, int(cfg.get("activity_timeout_s") or 300))
        self._state = {"status": "snapshotting"}

        snapshot = await workflow.execute_activity(
            snapshot_enabled_repos_prs_activity,
            {"repos": cfg.get("repos")},
            start_to_close_timeout=timedelta(seconds=timeout_s),
            retry_policy=_ACTIVITY_RETRY,
        )
        self._state = {"status": "triaging", "repos_scanned": snapshot.get("repos_scanned", 0)}

        result = await workflow.execute_activity(
            triage_and_route_prs_activity,
            {
                "prs": snapshot.get("prs") or [],
                "repos_scanned": snapshot.get("repos_scanned", 0),
                "repo_errors": snapshot.get("repo_errors") or [],
                "stale_days": cfg.get("stale_days"),
                "now_utc": workflow.now().isoformat(),
                "routing_table_path": cfg.get("routing_table_path"),
            },
            start_to_close_timeout=timedelta(seconds=timeout_s),
            retry_policy=_ACTIVITY_RETRY,
        )
        self._state = {
            "status": result.get("status", "completed"),
            "repos_scanned": result.get("repos_scanned", 0),
            "gate_b_handoffs": result.get("gate_b_handoffs", 0),
            "rework_dispatched": result.get("rework_dispatched", 0),
            "summary": result.get("summary", ""),
        }
        return result


async def ensure_daily_pr_schedule(
    client: Any,
    *,
    env_cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Idempotently register the daily cross-repo PR management Temporal Schedule (SKIP overlap)."""
    cfg = dict(env_cfg) if env_cfg is not None else _cfg_mod.daily_pr_management_env()
    sid = str(cfg["schedule_id"])
    cron = str(cfg["cron_expression"])
    tz = str(cfg["time_zone"])
    paused = bool(cfg.get("paused", False))
    task_queue = str(cfg.get("task_queue") or "chief-plt")

    sched = Schedule(
        action=ScheduleActionStartWorkflow(
            DailyCrossRepoPrManagementWorkflow.run,
            {"stale_days": int(cfg["stale_days"]), "activity_timeout_s": int(cfg["activity_timeout_s"])},
            id=WORKFLOW_ID_PATTERN.format(activity=sid),
            task_queue=task_queue,
        ),
        spec=ScheduleSpec(cron_expressions=[cron], time_zone_name=tz),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
        state=ScheduleState(paused=paused),
    )
    try:
        await client.create_schedule(sid, sched)
        return {
            "schedule_id": sid,
            "cron": cron,
            "time_zone": tz,
            "overlap_policy": "SKIP",
            "task_queue": task_queue,
            "already_exists": False,
        }
    except Exception as exc:
        if "already exists" in str(exc).lower():
            return {
                "schedule_id": sid,
                "cron": cron,
                "time_zone": tz,
                "overlap_policy": "SKIP",
                "task_queue": task_queue,
                "already_exists": True,
            }
        raise
