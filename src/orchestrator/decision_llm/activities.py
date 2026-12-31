"""Temporal decision and training activities (advisory only, never bypasses gates)."""
from __future__ import annotations

import dataclasses
import datetime as dt
import uuid

from temporalio import activity

from . import masking, mistake_memory, port, rbac, runtime_sovereignty, store, training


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
    mm_reads = 0
    eff_req = request
    mm_cfg = (cfg.get("decision_pipeline") or {}).get("mistake_memory") or {}
    req_area = (request.facts or {}).get("area")
    if mm_cfg.get("enabled") and req_area and not request.retrieved_precedents:
        ret = mistake_memory.retrieve_lessons(
            cfg,
            area=str(req_area),
            query_text=request.card_summary,
            actor=actor,
        )
        mm_reads = ret["io_metrics"]["reads"]
        formatted = [f"[{req_area}] {ls['summary']}" for ls in ret["lessons"]]
        eff_req = dataclasses.replace(request, retrieved_precedents=formatted)

    rule_advice = port.rules_advise(eff_req)
    # Deterministic rules pre-check short-circuits when disabled or already decided by deterministic rule
    if not dl_cfg.get("enabled", True) or (eff_req.facts or {}).get("deterministic_decided"):
        advice = rule_advice
        net_calls = 0
    else:
        adapter = port.build_adapter(dl_cfg["adapter"], dl_cfg, host_probe=host_probe)
        advice = adapter.advise(eff_req)
        net_calls = getattr(adapter, "last_network_calls", 0)

    decision_taken = taken or rule_advice.suggested

    rec = store.make_record(
        record_id=f"dec-{dt.datetime.now().strftime('%Y-%m-%d')}-{uuid.uuid4().hex[:8]}",
        decision_type=eff_req.decision_type,
        subject=eff_req.subject,
        inputs={
            "facts": eff_req.facts,
            "card_summary": eff_req.card_summary,
            "rules_in_force": eff_req.rules_in_force,
            "retrieved_precedents": eff_req.retrieved_precedents,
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
        "reads": rec_store.last_io["reads"] + mm_reads,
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
    runtime_snapshot: dict | None = None,
) -> training.TrainingResult:
    """Run training behind RBAC (`training.run`), optional runtime sovereignty gate, and single-loader adapter."""
    rbac.require_role(actor, "training.run")
    rs_cfg = cfg.get("runtime_sovereignty") or {}
    tr_cfg = cfg["training"]
    if rs_cfg.get("enforce_on_training") or tr_cfg.get("adapter") == "colab_cli" or runtime_snapshot is not None:
        runtime_sovereignty.verify_and_gate_runtime(
            cfg,
            runtime_snapshot=runtime_snapshot,
            actor=actor,
            run_id=job.run_id if job is not None else None,
        )
    if adapter is None:
        if tr_cfg["adapter"] == "colab_cli":
            adapter = training.ColabCliAdapter(tr_cfg, sovereignty_cfg=cfg)
        else:
            adapter = training.FakeTrainingAdapter(tr_cfg)
    return adapter.run_training(job, actor=actor)
