"""Temporal decision activity & audit recording (advisory only, never bypasses gates)."""
from __future__ import annotations

import datetime as dt
import uuid

from . import masking, port, rbac, store


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def run_decision_activity(
    cfg: dict,
    *,
    actor: dict | None,
    request: port.DecisionRequest,
    taken_by: str,
    rationale: str,
    taken: str | None = None,
    host_probe=None,
) -> dict:
    """Run rules pre-check + DecisionPort.advise and append a hash-linked masked record."""
    rbac.require_role(actor, "decision.advise")
    rbac.require_role(actor, "decision.record")

    dl_cfg = cfg["decision_llm"]
    adapter = port.build_adapter(dl_cfg["adapter"], dl_cfg, host_probe=host_probe)
    advice = adapter.advise(request)
    net_calls = getattr(adapter, "last_network_calls", 0)

    # Deterministic rules always decide when advisory or when shadow_mode is off
    rule_advice = port.rules_advise(request)
    decision_taken = taken or rule_advice.suggested

    rec = store.make_record(
        record_id=f"dec-{dt.datetime.now().strftime('%Y-%m-%d')}-{uuid.uuid4().hex[:8]}",
        decision_type=request.decision_type,
        subject=request.subject,
        inputs={
            "facts": request.facts,
            "card_summary": request.card_summary,
            "rules_in_force": request.rules_in_force,
            "retrieved_precedents": request.retrieved_precedents,
        },
        advice=advice.to_dict(),
        decision={
            "taken": decision_taken,
            "taken_by": taken_by,
            "taken_at": _now_iso(),
        },
        rationale=rationale,
    )
    masked_rec, _ = masking.mask_record(rec)
    rec_store = store.DecisionRecordStore(dl_cfg["store_file"])
    saved = rec_store.append(masked_rec)

    io_metrics = {
        "reads": rec_store.last_io["reads"],
        "writes": rec_store.last_io["writes"],
        "network_calls": net_calls,
    }
    return {
        "advice": advice.to_dict(),
        "record": saved,
        "gate_bypassed": False,
        "io_metrics": io_metrics,
    }
