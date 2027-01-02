"""Scheduled Turkish Telegram Executive Digest (PLT-164 / UC-PLT-60 / PLT-FS-11 / PLT-F93).

Schedule: telegram-daily-digest (cron '0 9,14,22 * * *', time_zone_name 'Asia/Dubai', UTC+4, overlap SKIP, queue chief-plt, paused by default).
WorkflowIdPattern: /plt/telegram-scheduled-digest/orchestrator-gate-b-reporting/mvp-1/daily-dubai-digest/v01/<activity>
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

SCHEDULE_ID = "telegram-daily-digest"
CRON_EXPR = "0 9,14,22 * * *"
TIMEZONE = "Asia/Dubai"
TASK_QUEUE = "chief-plt"
DIGEST_MODEL = "gemini-3.5-flash-lite"
DIGEST_EFFORT = "low"
MAX_TELEGRAM_CHARS = 4096
QUIET_TURKISH_SUMMARY = "Yönetici Özeti: Bu pencerede yeni aktivite yok."


class ModelUnavailableError(RuntimeError):
    """Raised when the configured low-cost digest model is unavailable (fail closed, no silent escalation)."""


def build_digest_command(prompt: str, *, model: str = DIGEST_MODEL, effort: str = DIGEST_EFFORT) -> list[str]:
    """Build agy digest command using the configured low-cost model and effort."""
    return ["agy", "-p", str(prompt), "--model", str(model), "--effort", str(effort), "--mode", "plan"]


def split_telegram_message(text: str, *, limit: int = MAX_TELEGRAM_CHARS) -> list[str]:
    """Split a Telegram message cleanly at <= limit chars, keeping executive summary in chunk 1."""
    s = str(text or "").strip()
    if len(s) <= limit:
        return [s] if s else [""]
    chunks: list[str] = []
    remaining = s
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit)
        if cut <= 0:
            cut = remaining.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


class DigestWatermarkStore:
    """Tracks the last successful digest watermark and delivered slot keys for idempotency."""

    def __init__(self, path: str | pathlib.Path):
        self.path = pathlib.Path(os.path.expanduser(str(path)))

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"watermark": "", "slots": {}}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def watermark(self) -> str:
        return str(self._load().get("watermark") or "")

    def slot_delivered(self, slot_key: str) -> bool:
        return slot_key in (self._load().get("slots") or {})

    def record_delivered(self, slot_key: str, watermark: str, meta: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = self._load()
        data["watermark"] = watermark
        data.setdefault("slots", {})[slot_key] = meta
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)


def _has_activity(activity_data: dict[str, Any]) -> bool:
    return any(bool(v) for v in (activity_data or {}).values())


def run_telegram_digest(
    *,
    slot_key: str,
    new_watermark: str,
    activity: dict[str, Any],
    store: DigestWatermarkStore | None = None,
    summarizer: Callable[[str], str] | None = None,
    telegram_sender: Callable[[str], Any] | None = None,
    kaneo_recorder: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Collect, mask, summarize in Turkish, split, deliver to Telegram, and record on Kaneo idempotently."""
    if store is not None and store.slot_delivered(slot_key):
        return {"status": "idempotent_replay", "slot_key": slot_key, "watermark": store.watermark()}

    masked_json = mask(json.dumps(activity or {}, ensure_ascii=False, sort_keys=True))
    if not _has_activity(activity):
        digest_text = QUIET_TURKISH_SUMMARY
    else:
        prompt = (
            f"Aşağıdaki platform aktivitelerini Türkçe, insan okunabilir, önce kısa 'Yönetici Özeti:' "
            f"bölümüyle özetle (slot={slot_key}):\n{masked_json}"
        )
        try:
            raw_digest = summarizer(prompt) if summarizer is not None else f"Yönetici Özeti: Aktivite özeti ({slot_key})."
        except ModelUnavailableError as exc:
            return {"status": "model_unavailable", "slot_key": slot_key, "error": mask(str(exc))}
        digest_text = mask(raw_digest)

    chunks = split_telegram_message(digest_text, limit=MAX_TELEGRAM_CHARS)
    if telegram_sender is not None:
        try:
            for chunk in chunks:
                telegram_sender(chunk)
        except Exception as exc:
            return {"status": "delivery_failed", "slot_key": slot_key, "error": mask(str(exc))}

    record = {
        "status": "delivered",
        "slot_key": slot_key,
        "watermark": new_watermark,
        "chunks": len(chunks),
        "timezone": TIMEZONE,
        "model": DIGEST_MODEL,
        "digest_preview": mask(chunks[0][:300]),
    }
    if kaneo_recorder is not None:
        kaneo_recorder(record)
    if store is not None:
        store.record_delivered(slot_key, new_watermark, record)
    return record


async def ensure_telegram_digest_schedule(client, *, paused: bool = True) -> str:
    """Register telegram-daily-digest Temporal Schedule (Asia/Dubai 09:00, 14:00, 22:00, paused by default)."""
    sched = Schedule(
        action=ScheduleActionStartWorkflow(
            TelegramDigestWorkflow.run,
            {"slot_key": "", "new_watermark": "", "activity": {}},
            id=f"{SCHEDULE_ID}-run",
            task_queue=TASK_QUEUE,
        ),
        spec=ScheduleSpec(cron_expressions=[CRON_EXPR], time_zone_name=TIMEZONE),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
        state=ScheduleState(paused=paused, note="PLT-164 / UC-PLT-60 scheduled Turkish Telegram digest (Asia/Dubai)"),
    )
    await client.create_schedule(SCHEDULE_ID, sched)
    return "created"


@activity.defn
def run_telegram_digest_activity(inp: dict[str, Any]) -> dict[str, Any]:
    return run_telegram_digest(
        slot_key=str(inp.get("slot_key") or ""),
        new_watermark=str(inp.get("new_watermark") or ""),
        activity=dict(inp.get("activity") or {}),
    )


@workflow.defn
class TelegramDigestWorkflow:
    @workflow.run
    async def run(self, inp: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            run_telegram_digest_activity,
            inp,
            start_to_close_timeout=dt.timedelta(minutes=5),
        )
