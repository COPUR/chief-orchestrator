"""Temporal-native owner message intake, truthful status report, and Kaneo lifecycle automation (PLT-276).

Trace: UC-PLT-145 / PLT-FS-96 / PLT-F195.
Zero new dependencies; no external bot/EL in loop; explicit retry/timeout/heartbeat policies.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import pathlib
import re
from typing import Any, Callable, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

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
    from .mask import mask as _mask

_LOGGER = logging.getLogger("orchestrator.temporal_intake_lifecycle")
_PLT276_HOOKS: dict[str, Any] = {}

INTAKE_RETRY_POLICY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=30),
    non_retryable_error_types=["ValueError", "PermissionError"],
)

SWEEP_RETRY_POLICY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=60),
    non_retryable_error_types=["ValueError"],
)

_PII_PATTERNS = (
    re.compile(r"(?:/[A-Za-z0-9_.-]+){2,}"),
    re.compile(r"~/[^\s'\",;:]+"),
    re.compile(r"\b(?:ali|[c\u00e7]opur)\b", re.I),
    re.compile(r"\b(?:istanbul|ankara|dubai|t[u\u00fc]rkiye|turkey)\b", re.I),
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
)

_FAMILY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("DEN", ("den", "daily-ev-news", "ev news", "scraper", "digest")),
    ("CON", ("con", "consent", "pnc", "plug-and-charge")),
    ("OPF", ("opf", "open finance", "open-finance", "tpp")),
    ("MSF", ("msf", "masrufi", "murabaha", "sharia", "islamic")),
    ("LEND", ("lend", "elms", "loan", "disbursement", "underwriting")),
    ("CBDC", ("cbdc", "digital dirham", "mbridge", "sweep-back")),
    ("PLT", ("plt", "orchestrator", "temporal", "kaneo", "gate a", "gate b", "telegram")),
)

_ESCALATED_TIER_PROFILES: dict[str, dict[str, Any]] = {
    "T1": {"escalated_tier": "T2", "effort": "medium", "thinking_mode": "on", "thinking_budget": 4096, "scored_floor": 0.70},
    "T2": {"escalated_tier": "T3", "effort": "high", "thinking_mode": "on", "thinking_budget": 8192, "scored_floor": 0.80},
    "T3": {"escalated_tier": "T4", "effort": "high", "thinking_mode": "on", "thinking_budget": 16384, "scored_floor": 0.88},
    "T4": {"escalated_tier": "T4", "effort": "high", "thinking_mode": "on", "thinking_budget": 16384, "scored_floor": 0.88},
}

_TRANSITION_MAP: dict[str, str] = {
    "dispatch": "in-progress",
    "pr_opened": "in-review",
    "pr_merged": "done",
}


def set_plt276_runtime_hooks(**hooks: Any) -> dict[str, Any]:
    for k, v in hooks.items():
        if v is not None:
            _PLT276_HOOKS[k] = v
    return dict(_PLT276_HOOKS)


def clear_plt276_runtime_hooks() -> None:
    _PLT276_HOOKS.clear()


def _safe_heartbeat(detail: str) -> None:
    try:
        activity.heartbeat(detail)
    except RuntimeError:
        pass


def redact_owner_text(text: str) -> str:
    """Strip personal names, locations, host paths, emails, and secrets before logging or Kaneo creation."""
    out = _mask(str(text or ""))
    for pat in _PII_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out.strip()


def classify_owner_message(text: str) -> dict[str, str]:
    """Deterministic local classification of plain owner text into family + category (zero external bot)."""
    low = str(text or "").lower()
    family = "PLT"
    for fam, kws in _FAMILY_KEYWORDS:
        if any(re.search(rf"\b{re.escape(kw)}\b", low) for kw in kws):
            family = fam
            break
    if any(w in low for w in ("bug", "fix", "hata", "crash", "fail", "broken")):
        category = "bug"
    elif any(w in low for w in ("rule", "policy", "golden", "gate")):
        category = "governance"
    elif any(w in low for w in ("deploy", "restart", "systemd", "docker", "status", "report")):
        category = "ops"
    else:
        category = "task"
    return {"family": family, "category": category}


@activity.defn(name="classify_and_route_owner_message")
def classify_and_route_owner_message(payload: dict[str, Any]) -> dict[str, Any]:
    """Classify plain owner text locally, create anonymized Kaneo card, route to family/orchestrator, reply outcome."""
    _safe_heartbeat("classify_start")
    msg_id = str(payload.get("msg_id") or "").strip()
    chat_id = str(payload.get("chat_id") or "").strip()
    raw_text = str(payload.get("text") or "").strip()
    if not raw_text:
        raise ValueError("owner intake message text must not be empty")

    cls = classify_owner_message(raw_text)
    anon_text = redact_owner_text(raw_text)
    family = cls["family"]
    category = cls["category"]
    title = f"[{family}][{category}] {anon_text[:96]}"
    description = f"Owner intake #{msg_id} ({category}, family={family}):\n{anon_text}"

    card_key = ""
    task_id = ""
    creator = _PLT276_HOOKS.get("kaneo_creator")
    if creator is not None:
        kres = creator(family=family, project=family, title=title, description=description)
        card_key = str((kres or {}).get("card_key") or "").strip()
        task_id = str((kres or {}).get("task_id") or "").strip()

    routed_target = f"chief-{family.lower()}"
    outcome_msg = f"Yönlendirildi: #{msg_id} -> {family} ({card_key or routed_target})"
    _LOGGER.info("owner_intake routed msg_id=%s family=%s category=%s card=%s", msg_id, family, category, card_key)

    sender = _PLT276_HOOKS.get("reply_sender")
    if sender is not None and chat_id:
        sender(chat_id, outcome_msg)

    _safe_heartbeat("classify_done")
    return {
        "msg_id": msg_id,
        "status": "routed",
        "family": family,
        "category": category,
        "card_key": card_key,
        "task_id": task_id,
        "routed_target": routed_target,
        "outcome": outcome_msg,
    }


@workflow.defn(name="OwnerMessageIntakeWorkflow")
class OwnerMessageIntakeWorkflow:
    """Signal-with-start Temporal workflow holding plain owner messages in history only (zero local store)."""

    def __init__(self) -> None:
        self._msg: dict[str, Any] | None = None
        self._state: dict[str, Any] = {"status": "waiting"}

    @workflow.signal
    async def ingest_message(self, payload: dict[str, Any]) -> None:
        self._msg = dict(payload)
        self._state = {"msg_id": str(payload.get("msg_id") or ""), "status": "received"}

    @workflow.query
    def intake_state(self) -> dict[str, Any]:
        return dict(self._state)

    @workflow.run
    async def run(self, initial: dict[str, Any] | None = None) -> dict[str, Any]:
        if initial and initial.get("text") and self._msg is None:
            self._msg = dict(initial)
        await workflow.wait_condition(lambda: self._msg is not None)
        res = await workflow.execute_activity(
            "classify_and_route_owner_message",
            self._msg,
            start_to_close_timeout=timedelta(seconds=60),
            heartbeat_timeout=timedelta(seconds=20),
            retry_policy=INTAKE_RETRY_POLICY,
        )
        self._state = dict(res)
        return dict(res)


async def signal_with_start_owner_intake(
    client: Any,
    *,
    msg_id: str,
    text: str,
    chat_id: str,
    task_queue: str | None = None,
) -> Any:
    """Invoke Temporal signal-with-start on OwnerMessageIntakeWorkflow."""
    tq = task_queue or _cfg_mod.plt276_env()["task_queue"]
    wf_id = f"/plt/orchestrator/owner-intake/v01/{msg_id}"
    payload = {"msg_id": str(msg_id), "text": str(text), "chat_id": str(chat_id)}
    return await client.start_workflow(
        OwnerMessageIntakeWorkflow.run,
        {},
        id=wf_id,
        task_queue=tq,
        start_signal="ingest_message",
        start_signal_args=[payload],
    )


# --- Part (B): Truthful Status Report Schedule + Parent/Child Workflows ---

def _render_report_via_deploy(snapshot: Mapping[str, Any]) -> tuple[str, list[str]]:
    import importlib.util
    rep_path = _cfg_mod.ROOT / "deploy/vm/status_report/report.py"
    spec = importlib.util.spec_from_file_location("plt276_status_report", rep_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    problems = mod.evaluate_sorunlar(snapshot)
    text = mod.render_truthful_status_report(snapshot)
    return text, problems


@activity.defn(name="collect_and_render_truthful_report")
def collect_and_render_truthful_report(payload: dict[str, Any]) -> dict[str, Any]:
    _safe_heartbeat("report_collect")
    env_cfg = _cfg_mod.plt276_env()
    collector = _PLT276_HOOKS.get("report_collector")
    snapshot = dict(collector()) if collector is not None else {
        "config_merge_mode": env_cfg["config_merge_mode"],
        "merges_6h": 0,
        "stale_in_progress_24h": 0,
        "failing_workflows": 0,
        "families": [],
    }
    snapshot.setdefault("config_merge_mode", env_cfg["config_merge_mode"])
    report_text, problems = _render_report_via_deploy(snapshot)
    sender = _PLT276_HOOKS.get("report_sender")
    if sender is not None:
        sender(report_text)
    _safe_heartbeat("report_done")
    return {"report": report_text, "problems": problems, "problems_count": len(problems)}


@workflow.defn(name="TruthfulStatusReportChildWorkflow")
class TruthfulStatusReportChildWorkflow:
    @workflow.run
    async def run(self, cfg: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            "collect_and_render_truthful_report",
            cfg,
            start_to_close_timeout=timedelta(seconds=90),
            heartbeat_timeout=timedelta(seconds=30),
            retry_policy=SWEEP_RETRY_POLICY,
        )


@workflow.defn(name="TruthfulStatusReportWorkflow")
class TruthfulStatusReportWorkflow:
    @workflow.run
    async def run(self, cfg: dict[str, Any]) -> dict[str, Any]:
        win = str(cfg.get("window") or "15m")
        return await workflow.execute_child_workflow(
            TruthfulStatusReportChildWorkflow.run,
            cfg,
            id=f"{workflow.info().workflow_id}/child/{win}",
        )


async def ensure_truthful_report_schedule(client: Any, *, env_cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    cfg = dict(env_cfg) if env_cfg is not None else _cfg_mod.plt276_env()
    sid = str(cfg["report_schedule_id"])
    iv = int(cfg["report_interval_s"])
    tq = str(cfg["task_queue"])
    sched = Schedule(
        action=ScheduleActionStartWorkflow(
            TruthfulStatusReportWorkflow.run,
            {"window": "15m"},
            id=f"/plt/orchestrator/truthful-status-report/v01/{sid}",
            task_queue=tq,
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(seconds=iv))]),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
        state=ScheduleState(paused=False),
    )
    try:
        await client.create_schedule(sid, sched)
        return {"schedule_id": sid, "interval_s": iv, "already_exists": False}
    except Exception as exc:
        if "already exists" in str(exc).lower():
            return {"schedule_id": sid, "interval_s": iv, "already_exists": True}
        raise


# --- Part (C): Kaneo Lifecycle Transitions + Stale/Duplicate Sweep ---

def apply_kaneo_lifecycle_transition(
    *,
    card_key: str,
    event: str,
    mover: Callable[[str, str], Any],
    commenter: Callable[[str, str], Any] | None = None,
    detail: str = "",
) -> dict[str, str]:
    ev = str(event or "").strip().lower()
    if ev not in _TRANSITION_MAP:
        raise ValueError(f"unsupported lifecycle event: {event!r}")
    new_status = _TRANSITION_MAP[ev]
    mover(card_key, new_status)
    if commenter is not None:
        commenter(card_key, redact_owner_text(f"[KaneoLifecycle] event={ev} status={new_status} {detail}".strip()))
    return {"card_key": card_key, "event": ev, "new_status": new_status}


def compute_escalated_debt_routing(*, card_key: str, current_tier: str) -> dict[str, Any]:
    """Escalate orphaned card debt to higher tier + thinking with scored effort floor (fail-closed, zero default)."""
    tier_u = str(current_tier or "").strip().upper()
    if tier_u not in _ESCALATED_TIER_PROFILES:
        raise ValueError(f"missing or invalid current_tier {current_tier!r} for {card_key}; refusing default effort")
    prof = dict(_ESCALATED_TIER_PROFILES[tier_u])
    return {
        "card_key": str(card_key).strip().upper(),
        "previous_tier": tier_u,
        **prof,
        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


@activity.defn(name="sweep_kaneo_lifecycle_activity")
def sweep_kaneo_lifecycle_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Sweep stale in-progress/in-review cards and archive duplicate cards (never delete)."""
    _safe_heartbeat("kaneo_sweep_start")
    stale_hours = float(payload.get("stale_hours") or _cfg_mod.plt276_env()["stale_hours"])
    lister = _PLT276_HOOKS.get("kaneo_cards_lister")
    mover = _PLT276_HOOKS.get("kaneo_mover")
    commenter = _PLT276_HOOKS.get("kaneo_commenter")
    archiver = _PLT276_HOOKS.get("kaneo_archiver")
    debt_rec = _PLT276_HOOKS.get("debt_recorder")

    cards = list(lister()) if lister is not None else []
    moved_done: list[str] = []
    returned_todo: list[str] = []
    archived_dupes: list[str] = []

    for c in cards:
        ck = str(c.get("card_key") or "").strip()
        st = str(c.get("status") or "").strip().lower()
        age_h = float(c.get("age_hours") or 0.0)
        if st in ("in-progress", "in-review"):
            if bool(c.get("pr_merged")):
                if mover is not None:
                    mover(ck, "done")
                if commenter is not None:
                    commenter(ck, redact_owner_text(f"[KaneoSweep] PR merged ({c.get('merge_sha', '')}); moved to done."))
                moved_done.append(ck)
            elif age_h > stale_hours and not bool(c.get("active_workflow")):
                debt = compute_escalated_debt_routing(card_key=ck, current_tier=str(c.get("current_tier") or ""))
                if mover is not None:
                    mover(ck, "to-do")
                if commenter is not None:
                    commenter(
                        ck,
                        redact_owner_text(
                            f"[KaneoSweep] Orphaned >{int(stale_hours)}h; returned to to-do with escalated routing "
                            f"tier={debt['escalated_tier']} effort={debt['effort']} think={debt['thinking_mode']}:{debt['thinking_budget']}."
                        ),
                    )
                if debt_rec is not None:
                    debt_rec(debt)
                returned_todo.append(ck)

    _safe_heartbeat("kaneo_sweep_dupes")
    by_title: dict[str, list[dict[str, Any]]] = {}
    for c in cards:
        st = str(c.get("status") or "").strip().lower()
        if st in ("done", "archived"):
            continue
        norm_title = re.sub(r"\s+", " ", str(c.get("title") or "").strip().lower())
        if norm_title:
            by_title.setdefault(norm_title, []).append(c)

    for _, grp in by_title.items():
        if len(grp) <= 1:
            continue
        grp.sort(key=lambda x: (int(x.get("created_order") or 0), -float(x.get("age_hours") or 0.0)))
        canonical = str(grp[0].get("card_key") or "")
        for dup in grp[1:]:
            dck = str(dup.get("card_key") or "")
            if archiver is not None:
                archiver(dck)
            if commenter is not None:
                commenter(dck, redact_owner_text(f"[KaneoSweep] Archived duplicate of {canonical} (never deleted)."))
            archived_dupes.append(dck)

    _safe_heartbeat("kaneo_sweep_done")
    return {
        "moved_done": moved_done,
        "returned_todo": returned_todo,
        "archived_dupes": archived_dupes,
        "deleted": 0,
    }


@workflow.defn(name="KaneoLifecycleSweepChildWorkflow")
class KaneoLifecycleSweepChildWorkflow:
    @workflow.run
    async def run(self, cfg: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            "sweep_kaneo_lifecycle_activity",
            cfg,
            start_to_close_timeout=timedelta(seconds=120),
            heartbeat_timeout=timedelta(seconds=30),
            retry_policy=SWEEP_RETRY_POLICY,
        )


@workflow.defn(name="KaneoLifecycleWorkflow")
class KaneoLifecycleWorkflow:
    @workflow.run
    async def run(self, cfg: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_child_workflow(
            KaneoLifecycleSweepChildWorkflow.run,
            cfg,
            id=f"{workflow.info().workflow_id}/child/sweep",
        )


async def ensure_kaneo_lifecycle_schedule(client: Any, *, env_cfg: Mapping[str, Any] | None = None) -> dict[str, Any]:
    cfg = dict(env_cfg) if env_cfg is not None else _cfg_mod.plt276_env()
    sid = str(cfg["kaneo_schedule_id"])
    iv = int(cfg["kaneo_interval_s"])
    tq = str(cfg["task_queue"])
    sched = Schedule(
        action=ScheduleActionStartWorkflow(
            KaneoLifecycleWorkflow.run,
            {"stale_hours": int(cfg["stale_hours"])},
            id=f"/plt/orchestrator/kaneo-lifecycle/v01/{sid}",
            task_queue=tq,
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(seconds=iv))]),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
        state=ScheduleState(paused=False),
    )
    try:
        await client.create_schedule(sid, sched)
        return {"schedule_id": sid, "interval_s": iv, "already_exists": False}
    except Exception as exc:
        if "already exists" in str(exc).lower():
            return {"schedule_id": sid, "interval_s": iv, "already_exists": True}
        raise
