#!/usr/bin/env python3
"""Backfill agent-economics routing records since 28 Dec 2026 00:00 TSİ from Temporal chief workflow
histories and agy result files. Idempotent (dispatch_key unique). Unknown fields stay NULL.

Usage: backfill.py [--dry-run]
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3] / "src"))
from orchestrator import agent_economics_ledger as AEL  # noqa: E402

FAMILIES = ["PLT", "DEN", "CON", "LEND", "MSF", "OPF", "PLT-BA", "BDAT-BA", "CBDC"]
SINCE = dt.datetime.fromisoformat(AEL.BACKFILL_SINCE_ISO)
HANDOVER = pathlib.Path.home() / "grok-handover"


def _dec(payloads):
    out = []
    for pl in payloads.payloads:
        try:
            out.append(json.loads(pl.data.decode()))
        except Exception:
            out.append(None)
    return out


def _agy_result(result: object) -> dict | None:
    if not isinstance(result, dict):
        return None
    rp = str(result.get("result_path") or "")
    if not rp:
        return None
    p = pathlib.Path(rp)
    if not p.is_absolute():
        p = HANDOVER / rp
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


async def collect() -> list[dict]:
    from temporalio.client import Client
    from temporalio.service import RPCError

    client = await Client.connect("127.0.0.1:7233", namespace="agentops")
    rows: list[dict] = []
    targets: list[tuple[str, str | None]] = []
    for fam in FAMILIES:
        wf_id = f"chief-{fam}"
        try:
            desc = await client.get_workflow_handle(wf_id).describe()
        except Exception:
            print(f"{wf_id}: skipped (not found)")
            continue
        rid: str | None = desc.run_id
        seen: set[str] = set()
        while rid and rid not in seen:
            seen.add(rid)
            targets.append((wf_id, rid))
            h0 = client.get_workflow_handle(wf_id, run_id=rid)
            prev = None
            async for e0 in h0.fetch_history_events():
                prev = e0.workflow_execution_started_event_attributes.continued_execution_run_id or None
                break
            rid = prev
    for wf_id, run_id in targets:
        if True:
            handle = client.get_workflow_handle(wf_id, run_id=run_id)
            sched: dict[int, tuple] = {}
            try:
                async for e in handle.fetch_history_events():
                    if e.HasField("activity_task_scheduled_event_attributes"):
                        a = e.activity_task_scheduled_event_attributes
                        sched[e.event_id] = (a.activity_type.name, _dec(a.input), e.event_time.ToDatetime(dt.timezone.utc))
                        continue
                    sid = None
                    outcome = None
                    result = None
                    failure = None
                    if e.HasField("activity_task_completed_event_attributes"):
                        a = e.activity_task_completed_event_attributes
                        sid, outcome = a.scheduled_event_id, "completed"
                        result = (_dec(a.result) or [None])[0]
                    elif e.HasField("activity_task_failed_event_attributes"):
                        a = e.activity_task_failed_event_attributes
                        sid, outcome = a.scheduled_event_id, "failed"
                        f = a.failure
                        failure = f.message
                        if f.HasField("cause") and f.cause.message:
                            failure = f.cause.message
                    elif e.HasField("activity_task_timed_out_event_attributes"):
                        sid, outcome = e.activity_task_timed_out_event_attributes.scheduled_event_id, "timeout"
                    if sid is None or sid not in sched:
                        continue
                    name, inp, at = sched[sid]
                    if name != "dispatch_vm_chief_order" or at < SINCE:
                        continue
                    if isinstance(result, dict) and result.get("status"):
                        outcome = str(result.get("status"))
                    pass
                    rows.append(
                        AEL.backfill_record_from_dispatch(
                            workflow_id=wf_id,
                            run_id=run_id,
                            scheduled_event_id=sid,
                            scheduled_at=at,
                            activity_input=inp,
                            outcome=outcome or "unknown",
                            result=result,
                            failure_message=failure,
                            agy_result=_agy_result(result),
                        )
                    )
            except RPCError as exc:
                print(f"{wf_id}: skipped ({exc.message[:80]})")
    return rows


def main() -> int:
    dry = "--dry-run" in sys.argv
    rows = asyncio.run(collect())
    ledger = AEL.PgAgentEconomicsLedger()
    inserted = 0
    for rec in rows:
        if dry:
            continue
        if ledger.append(rec).get("inserted"):
            inserted += 1
    with_rd = sum(1 for r in rows if r.get("event") == "routing_decision")
    with_tokens = sum(1 for r in rows if r.get("tokens") is not None)
    print(f"candidates={len(rows)} with_routing_decision={with_rd} with_tokens={with_tokens} inserted={inserted} dry_run={dry}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
