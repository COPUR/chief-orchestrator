"""Temporal schedule and workflow for 5-minute quota snapshots and RED band alerts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any

from temporalio import activity, workflow
from temporalio.client import (
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
    ScheduleUpdate,
    ScheduleUpdateInput,
)
from temporalio.common import RetryPolicy

from . import quota_governor as QG

LOG = logging.getLogger("orchestrator.quota_governor")

SCHEDULE_ID = "quota-snapshot"
WORKFLOW_ID_PREFIX = "quota-snapshot"
TASK_QUEUE = "chief-plt"
INTERVAL_SECONDS = 300


def _format_red_alert(state: dict[str, Any]) -> str:
    w = state.get("weekly_remaining_pct")
    f = state.get("five_hour_remaining_pct")
    burn = float(state.get("burn_rate_pct_per_hr") or 0.0)
    pace = float(state.get("pace_target_pct_per_hr") or 0.0)
    w_s = f"%{w:.1f}" if w is not None else "bilinmiyor"
    f_s = f"%{f:.1f}" if f is not None else "bilinmiyor"
    return (
        f"[KOTA RED] Gemini kotası RED bandına geçti.\n"
        f"Haftalık kalan: {w_s} | 5 saatlik kalan: {f_s}\n"
        f"Yakım hızı: {burn:.2f}%/sa (hedef: {pace:.2f}%/sa)\n"
        f"Neden: {state.get('reason', '-')}\n"
        f"Aksiyon: T2 tavanı (borç/rework tabanı korunur), aile başı eşzamanlılık=1, yeni özellik setleri duraklatıldı."
    )


def run_quota_snapshot_once(
    *,
    store: Any = None,
    usage_runner: Any = None,
    alert_sender: Any = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Collect one `agy usage` snapshot, persist to Postgres, evaluate band, alert on RED entry."""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    st = store or QG.PgQuotaStore()
    rows = usage_runner() if usage_runner is not None else QG.run_agy_usage(now_utc=now)
    inserted = st.insert_snapshots(rows)
    recent = st.read_recent_snapshots(window_minutes=90, pool=QG.QUOTA_POOL_GEMINI)
    prev = st.read_latest_band_transition()
    metrics = QG.compute_burn_and_pace(recent, now_utc=now, pool=QG.QUOTA_POOL_GEMINI)
    state = QG.evaluate_quota_band_from_snapshots(
        recent,
        prev_band=prev.get("band") if prev else None,
        prev_band_entered_at=prev.get("ts") if prev else None,
        now_utc=now,
        metrics=metrics,
    )
    alerted = False
    entering_red = state["band"] == QG.BAND_RED and (prev is None or prev.get("band") != QG.BAND_RED)
    if entering_red:
        try:
            if alert_sender is not None:
                alert_sender(_format_red_alert(state))
            else:
                from . import health_monitor as HM
                HM.send_telegram(HM.defaults(), _format_red_alert(state))
            alerted = True
        except Exception as exc:
            LOG.warning("quota RED Telegram alert failed: %s", exc)

    if prev is None or state["transitioned"] or alerted:
        st.record_band_transition(state, alerted=alerted)

    calibration: dict[str, Any] = {}
    try:
        from . import quota_calibration as QC

        calibration = QC.recalibrate(pace_target=float(state.get("pace_target_pct_per_hr") or 0.0))
    except Exception as exc:
        LOG.warning("pace calibration skipped: %s", type(exc).__name__)
        calibration = {"error": type(exc).__name__}

    return {
        "inserted": inserted,
        "alerted": alerted,
        "pace_calibration": {
            k: calibration.get(k)
            for k in ("weekly_pct_per_million", "tier_cost_pct", "concurrency_cap", "session_pct_per_hr", "stored", "error")
        },
        **state,
    }


@activity.defn(name="quota_snapshot_activity")
def quota_snapshot_activity(payload: dict[str, Any]) -> dict[str, Any]:
    return run_quota_snapshot_once()


@workflow.defn(name="QuotaSnapshotWorkflow")
class QuotaSnapshotWorkflow:
    """5-minute scheduled workflow that snapshots agy usage and updates the quota band."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            "quota_snapshot_activity",
            payload or {},
            start_to_close_timeout=timedelta(seconds=60),
            retry_policy=RetryPolicy(maximum_attempts=2, initial_interval=timedelta(seconds=5)),
        )


def _schedule_spec() -> Schedule:
    return Schedule(
        action=ScheduleActionStartWorkflow(
            QuotaSnapshotWorkflow.run,
            {},
            id=WORKFLOW_ID_PREFIX,
            task_queue=TASK_QUEUE,
            execution_timeout=timedelta(minutes=2),
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(seconds=INTERVAL_SECONDS))]),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
    )


async def ensure_quota_snapshot_schedule(client: Any) -> dict[str, Any]:
    sched = _schedule_spec()
    try:
        await client.create_schedule(SCHEDULE_ID, sched)
        return {"schedule_id": SCHEDULE_ID, "status": "created"}
    except Exception:
        handle = client.get_schedule_handle(SCHEDULE_ID)
        await handle.update(lambda _inp: ScheduleUpdate(schedule=sched))
        return {"schedule_id": SCHEDULE_ID, "status": "updated"}


async def startup(client: Any, c: dict[str, Any]) -> None:
    if str((c.get("worker") or {}).get("queue") or "") != TASK_QUEUE:
        return
    try:
        res = await ensure_quota_snapshot_schedule(client)
        LOG.info("quota-snapshot schedule ensured: %s", res)
    except Exception as exc:
        LOG.warning("quota-snapshot schedule ensure failed: %s", exc)
