"""ORCH-24: Temporal-orchestrated nightly training loop across pipeline stages 1-8."""
from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import json
import os
import pathlib
import uuid

from temporalio import activity, workflow

from . import area_tagger, colab_masker, mistake_memory, outcome_labeller, rbac, stratified_eval, training


def _now_tag() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _select_available_gpu(colab_cfg: dict, unavailable_gpus: set[str] | None) -> str:
    blocked = {str(g).upper() for g in (unavailable_gpus or set())}
    for cand in colab_cfg.get("gpu_fallbacks") or [colab_cfg.get("gpu", "A100")]:
        if str(cand).upper() not in blocked:
            return str(cand)
    raise RuntimeError("no GPU available from fallback list")


def _save_run_record(run_log_dir: pathlib.Path, run_id: str, payload: dict) -> pathlib.Path:
    run_log_dir.mkdir(parents=True, exist_ok=True)
    out = run_log_dir / f"{run_id}.json"
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, sort_keys=True, indent=2), encoding="utf-8")
    os.replace(tmp, out)
    return out


def _write_colab_training_dataset(export_dir: pathlib.Path, run_id: str, records: list[dict]) -> tuple[pathlib.Path, pathlib.Path]:
    export_dir.mkdir(parents=True, exist_ok=True)
    ds_p = export_dir / f"train-{run_id}.jsonl"
    mf_p = export_dir / f"train-{run_id}.manifest.json"
    ds_tmp = ds_p.with_suffix(".tmp")
    with ds_tmp.open("w", encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n")
    os.replace(ds_tmp, ds_p)
    sha = hashlib.sha256(ds_p.read_bytes()).hexdigest()
    mf_tmp = mf_p.with_suffix(".tmp")
    mf_tmp.write_text(json.dumps({"sha256": sha, "records": len(records)}, sort_keys=True), encoding="utf-8")
    os.replace(mf_tmp, mf_p)
    return ds_p, mf_p


def run_nightly_pipeline(
    cfg: dict,
    collected_chains: list[dict],
    *,
    eval_path: str | pathlib.Path,
    eval_sha256: str | pathlib.Path,
    predictions: list[dict] | None = None,
    baseline: dict | None = None,
    adapter: training.TrainingPort | None = None,
    unavailable_gpus: set[str] | None = None,
    forced_leak_report: dict | None = None,
    actor: dict | None,
) -> dict:
    """Execute nightly learning loop in strict designed order with fail-safe unit/artifact logging and stop-in-finally."""
    rbac.require_role(actor, "pipeline.train")
    dp = cfg["decision_pipeline"]
    nl = dp["nightly_loop"]
    if not dp.get("enabled", True) or not nl.get("enabled", False):
        return {"status": "disabled", "training_started": False, "steps_executed": []}

    run_id = f"nightly-{_now_tag()}-{uuid.uuid4().hex[:6]}"
    run_log_dir = pathlib.Path(nl["run_log_dir"])
    steps: list[str] = ["collect_and_join"]
    orch_actor = {"user": str((actor or {}).get("user") or "nightly-wf"), "role": "orchestrator"}
    lead_actor = {"user": str((actor or {}).get("user") or "nightly-wf"), "role": "lead"}

    # Step 2: outcome labelling at verification-loop close (open chains stay waiting)
    steps.append("outcome_label")
    labelled = outcome_labeller.label_chains(cfg, collected_chains, actor=lead_actor)
    closed_records = [r for r in labelled["records"] if r.get("loop_closed")]
    open_waiting = sum(1 for r in labelled["records"] if not r.get("loop_closed"))

    # Merge original text/role onto records for area tagging while preserving closed/trace fields
    by_key = {c.get("card_key"): c for c in collected_chains}
    enriched = [{**by_key.get(r.get("card_key"), {}), **r} for r in labelled["records"]]

    # Step 3: rules-first area tagging
    steps.append("area_tag")
    tagged = area_tagger.tag_items(cfg, enriched, actor=orch_actor)

    # Step 4: update mistake memory (always runs even if training is skipped or leaks block)
    steps.append("update_mistake_memory")
    mm_res = mistake_memory.update_mistake_memory(cfg, tagged["items"], actor=orch_actor, training_skipped=False)

    # Step 5: mask on Colab CPU runtime (never on Mac)
    steps.append("colab_mask")
    colab_dir = pathlib.Path(dp["colab_masking"]["export_dir"])
    colab_dir.mkdir(parents=True, exist_ok=True)
    raw_pkg = colab_dir / f"{run_id}-raw.jsonl.gz"
    closed_tagged = [item for item in tagged["items"] if item.get("loop_closed")]
    with gzip.open(raw_pkg, "wt", encoding="utf-8") as fh:
        for item in closed_tagged:
            fh.write(json.dumps(item, sort_keys=True, ensure_ascii=False) + "\n")
    mask_res = colab_masker.run_colab_masking(cfg, raw_pkg, actor=orch_actor)

    # Step 6: 0-leak gate (forced_leak_report supported for fault-injection testing)
    steps.append("zero_leak_gate")
    leak_report = forced_leak_report if forced_leak_report is not None else mask_res["leak_report"]
    if int(leak_report.get("total_leaks", 0)) > 0:
        summary = {
            "run_id": run_id,
            "status": "blocked_leak",
            "steps_executed": steps,
            "training_started": False,
            "mistake_memory_updated": True,
            "leak_report": leak_report,
            "open_chains_waiting": open_waiting,
            "closed_examples_count": len(closed_records),
            "units_used": 0.0,
            "artifacts_saved": True,
        }
        _save_run_record(run_log_dir, run_id, summary)
        return summary

    # Step 7: skip training if too few new labelled closed-chain examples (mistake memory already updated)
    steps.append("check_min_examples")
    min_examples = int(nl["min_new_labelled_examples"])
    if len(closed_records) < min_examples:
        summary = {
            "run_id": run_id,
            "status": "skipped_too_few_examples",
            "reason": f"closed_examples={len(closed_records)} < min_new_labelled_examples={min_examples}",
            "steps_executed": steps,
            "training_started": False,
            "mistake_memory_updated": True,
            "mm_written": mm_res["lessons_written"],
            "open_chains_waiting": open_waiting,
            "closed_examples_count": len(closed_records),
            "units_used": 0.0,
            "artifacts_saved": True,
        }
        _save_run_record(run_log_dir, run_id, summary)
        return summary

    # Step 8: Colab Pro+ training with GPU fallback (A100 -> L4 -> T4), units logging & artifact save before stop
    steps.append("train")
    tr_cfg = dict(cfg["training"])
    selected_gpu = _select_available_gpu(tr_cfg["colab"], unavailable_gpus)
    tr_cfg["colab"] = {**tr_cfg["colab"], "gpu": selected_gpu}
    if adapter is None:
        adapter = training.ColabCliAdapter(tr_cfg) if tr_cfg["adapter"] == "colab_cli" else training.FakeTrainingAdapter(tr_cfg)
    elif hasattr(adapter, "colab_cfg"):
        adapter.colab_cfg = {**adapter.colab_cfg, "gpu": selected_gpu}

    with gzip.open(mask_res["output_file"], "rt", encoding="utf-8") as fh:
        masked_closed = [json.loads(l) for l in fh if l.strip()]
    ds_p, mf_p = _write_colab_training_dataset(colab_dir, run_id, masked_closed)
    job = training.TrainingJob(
        run_id=run_id,
        dataset_path=str(ds_p),
        manifest_path=str(mf_p),
        base_model=cfg["decision_llm"]["darwin"]["model_id"],
        estimated_units=float(nl["estimated_units_per_run"]),
    )

    budget_before = adapter.check_budget(job.estimated_units)
    tr_res: training.TrainingResult | None = None
    tr_error: str | None = None
    units_used = 0.0
    try:
        tr_res = adapter.run_training(job, actor=actor)
        units_used = float(tr_res.units_used)
    except Exception as exc:  # noqa: BLE001 - capture failure/timeout so units+logs persist
        tr_error = f"{type(exc).__name__}: {exc}"
        units_used = 0.0
    finally:
        fetched = adapter.fetch_artifacts(run_id)
        if tr_res is not None and tr_res.session_name and not getattr(adapter, "stopped_sessions", None):
            adapter.stop(tr_res.session_name)

    if tr_error is not None or tr_res is None:
        summary = {
            "run_id": run_id,
            "status": "failed",
            "error": tr_error,
            "steps_executed": steps,
            "training_started": True,
            "gpu_used": selected_gpu,
            "units_used": units_used,
            "balance_before": budget_before.balance_units,
            "artifacts_saved": True,
            "fetched_artifacts": fetched,
        }
        _save_run_record(run_log_dir, run_id, summary)
        return summary

    # Step 9 & 10: Stratified locked eval + keep or revert
    steps.append("stratified_eval")
    eval_res = stratified_eval.evaluate_locked_run(
        cfg,
        eval_path,
        eval_sha256,
        predictions or [],
        baseline=baseline or {},
        actor=lead_actor,
    )
    steps.append("keep_or_revert")
    summary = {
        "run_id": run_id,
        "status": "succeeded",
        "steps_executed": steps,
        "training_started": True,
        "open_chains_waiting": open_waiting,
        "closed_examples_count": len(closed_records),
        "gpu_used": tr_res.gpu_used,
        "units_used": units_used,
        "balance_before": budget_before.balance_units,
        "artifacts_saved": True,
        "fetched_artifacts": fetched,
        "eval_result": eval_res,
        "keep_decision": eval_res["decision"],
    }
    _save_run_record(run_log_dir, run_id, summary)
    return summary


@activity.defn
def run_nightly_pipeline_activity(cfg: dict, collected_chains: list[dict], eval_path: str, eval_sha256: str, actor: dict) -> dict:
    """Temporal activity entrypoint wrapping `run_nightly_pipeline` with positional args only."""
    return run_nightly_pipeline(cfg, collected_chains, eval_path=eval_path, eval_sha256=eval_sha256, actor=actor)


@workflow.defn
class NightlyDecisionTrainingWorkflow:
    """Temporal workflow running the nightly decision-model pipeline loop behind feature flag & RBAC."""

    @workflow.run
    async def run(self, cfg: dict, collected_chains: list[dict], eval_path: str, eval_sha256: str, actor: dict) -> dict:
        return await workflow.execute_activity(
            run_nightly_pipeline_activity,
            args=[cfg, collected_chains, eval_path, eval_sha256, actor],
            schedule_to_close_timeout=dt.timedelta(minutes=30),
        )
