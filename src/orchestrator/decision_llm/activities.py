"""Temporal decision and training activities (advisory only, never bypasses gates)."""
from __future__ import annotations

import datetime as dt
import uuid

from temporalio import activity

from . import masking, port, rbac, store, training


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


@activity.defn
def run_decision_activity(
    cfg: dict,
    actor: dict | None = None,
    request: port.DecisionRequest | None = None,
    taken_by: str = "rules",
    rationale: str = "",
    taken: str | None = None,
    host_probe=None,
) -> dict:
    """Run deterministic rules pre-check first, then DecisionPort.advise if enabled; append masked hash-linked record."""
    rbac.require_role(actor, "decision.advise")
    rbac.require_role(actor, "decision.record")

    dl_cfg = cfg["decision_llm"]
    rule_advice = port.rules_advise(request)
    # Deterministic rules pre-check short-circuits when disabled or already decided by deterministic rule
    if not dl_cfg.get("enabled", True) or (request.facts or {}).get("deterministic_decided"):
        advice = rule_advice
        net_calls = 0
    else:
        adapter = port.build_adapter(dl_cfg["adapter"], dl_cfg, host_probe=host_probe)
        advice = adapter.advise(request)
        net_calls = getattr(adapter, "last_network_calls", 0)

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


@activity.defn
def run_training_activity(
    cfg: dict,
    actor: dict | None = None,
    job: training.TrainingJob | None = None,
    adapter: training.TrainingPort | None = None,
) -> training.TrainingResult:
    """Run training behind RBAC (`training.run`) and adapter selection from single config loader."""
    rbac.require_role(actor, "training.run")
    tr_cfg = cfg["training"]
    if adapter is None:
        if tr_cfg["adapter"] == "colab_cli":
            adapter = training.ColabCliAdapter(tr_cfg)
        else:
            adapter = training.FakeTrainingAdapter(tr_cfg)
    return adapter.run_training(job, actor=actor)
