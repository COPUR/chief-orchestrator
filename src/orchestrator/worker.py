import asyncio, concurrent.futures, os, logging
from temporalio.worker import Worker
from .client import connect
from . import health_monitor_wf as HM, quota_governor_wf as QG
from . import missing_tier_recovery as MTR, activities as A, chief_feed as CF, daily_pr_management as DPM, debt_escalation as DE, gate_b_prod as GBP, model_routing as MR, namespace_cutover as NC, release_wf as RW, telegram_colab_llm as TLLM, agent_economics_ledger as AEL, vm_dispatch as VMD, workerboot as WB, debt_reconcile as DRC
from .workflows import CardWorkflow, ChiefWorkflow, TddGateProgram, SecurityProgram, PolicyProgram, SweepWorkflow, PrGateWorkflow

ACTS = [A.mac_guard, A.kaneo_card, A.render_spec, A.dispatch, VMD.dispatch_vm_chief_order, A.pr_snapshot, A.evaluate_ci, A.evaluate_approvals,
        A.tdd_gate, A.policy_gate, A.security_scan, A.zerosec_scan, A.merge_decision, A.kaneo_done, A.nudge, A.escalate, A.list_open_prs, A.record_sweep,
        TLLM.start_colab_llm_session, TLLM.stop_colab_llm_session,
        CF.chief_feed_inspect_board, CF.chief_feed_next_approved_order, CF.chief_feed_enqueue_order, CF.ba_mvp_iteration_generate, CF.chief_feed_cap_rework_intake, CF.chief_feed_convert_kaneo_backlog,
        GBP.gate_b_production_sweep_activity,
        DE.escalate_tier_activity, DE.redraft_bad_input_activity,
        MR.routing_compute_decision, AEL.routing_record_dispatch, AEL.routing_record_refusal_debt,
        NC.namespace_cutover_preflight_activity, NC.namespace_cutover_rollback_activity, NC.change_only_intake_poll_activity, NC.namespace_start_family_workflow_activity,
        MTR.rescore_unrouted_card_activity, MTR.reconcile_missing_tier_refusals_activity, DRC.debt_reconcile_activity,
        DPM.snapshot_enabled_repos_prs_activity, DPM.triage_and_route_prs_activity] + RW.ACTIVITIES + A.LIVE_ACTIVITIES + [HM.vm_health_monitor_activity, QG.quota_snapshot_activity]


WORKFLOWS = [CardWorkflow, ChiefWorkflow, TddGateProgram, SecurityProgram, PolicyProgram, SweepWorkflow, PrGateWorkflow, TLLM.ColabLLMSessionWorkflow, CF.ChiefFeedWorkflow, CF.BaMvpIterationWorkflow, GBP.GateBProductionMergeWorkflow, DE.FailureRecoveryWorkflow, DE.DebtEscalationChildWorkflow, MR.RoutingDecisionWorkflow, NC.FamilyNamespaceCutoverWorkflow, NC.ChangeOnlyIntakePollWorkflow, DRC.DebtReconcileWorkflow, DPM.DailyCrossRepoPrManagementWorkflow] + RW.WORKFLOWS + [HM.VmHealthMonitorWorkflow, QG.QuotaSnapshotWorkflow]


def build_workers(client, c, ex=None, *, serve_architecture_feeds=False):
    """The queue's worker plus, when intake.colocate_on names this queue, the intake worker in the same process (an
    approved launchd worker; the owner 9 Dec 2026 15:31: no new launchd jobs)."""
    ex = ex or concurrent.futures.ThreadPoolExecutor(max_workers=4)
    q = c["worker"]["queue"]
    ws = [Worker(client, task_queue=q, workflows=WORKFLOWS, activities=ACTS, activity_executor=ex, max_concurrent_activities=3,
                 max_task_queue_activities_per_second=2.0, max_concurrent_workflow_tasks=10)]
    if serve_architecture_feeds and q == "chief-plt":
        # The existing BA schedules and their pending workflows already use these queues.
        for family in CF.ARCHITECTURE_FEED_FAMILIES:
            ws.append(Worker(client, task_queue=f"chief-{family.lower()}", workflows=WORKFLOWS, activities=ACTS,
                             activity_executor=ex, max_concurrent_activities=3,
                             max_task_queue_activities_per_second=2.0, max_concurrent_workflow_tasks=10))
    if c["intake"].get("colocate_on") and c["intake"]["colocate_on"] == q:
        from .intake import worker as IW
        ws.append(IW.build_worker(client, c)[0])
    return ws


async def _intake_bridge_poller(client, c):
    from .intake import bridge as IB
    q = c["worker"]["queue"]
    if not IB.should_colocate_intake(q, colocate_on=str(c["intake"].get("colocate_on") or "")):
        return
    loop = asyncio.get_running_loop()

    def signaller(wf_id, sig_name, payload, _tq):
        asyncio.run_coroutine_threadsafe(client.get_workflow_handle(wf_id).signal(sig_name, payload), loop).result(timeout=15)

    interval = int((c["intake"].get("sources") or {}).get("kaneo", {}).get("poll_interval_s", 300))
    while True:
        try:
            await asyncio.to_thread(IB.poll_once, c, signaller=signaller)
        except Exception as exc:
            logging.getLogger("orchestrator.worker").warning("intake bridge poll failed: %s", exc)
        await asyncio.sleep(interval)


async def maybe_ensure_chief_feed_schedules(client, c):
    """Idempotently ensure per-family chief feed schedules at startup on the designated queue (preserves CON/BA paused)."""
    from . import config
    env_cfg = config.chief_feed_env()
    target_q = str(env_cfg.get("ensure_queue") or "").strip()
    cur_q = str((c.get("worker") or {}).get("queue") or "").strip()
    if not target_q or cur_q != target_q:
        return None
    try:
        return await CF.ensure_chief_feed_schedules(client)
    except Exception as exc:
        logging.getLogger("orchestrator.worker").warning("chief feed schedule ensure skipped: %s", exc)
        return None


def install_runtime_debt_store(c: dict):
    """Install the configured Postgres/file debt store from orchestrator config onto feed and Gate B activities."""
    if not isinstance(c.get("release"), dict) or not c["release"]:
        return None
    debt_store = DE.open_debt_store(c)
    CF.set_chief_feed_runtime_hooks(debt_store=debt_store)
    CF._RUNTIME_HOOKS["recheck_dispatch_debt"] = True
    GBP.set_gate_b_runtime_hooks(debt_store=debt_store)
    NC.set_namespace_cutover_hooks(debt_store=debt_store)
    DPM.set_daily_pr_runtime_hooks(debt_store=debt_store)
    return debt_store


async def main():
    rot = WB.boot()
    try:
        from . import config
        c_ = config.load()
        install_runtime_debt_store(c_)
        c = await WB.connect_with_retry()
        await maybe_ensure_chief_feed_schedules(c, c_)
        try:
            await GBP.ensure_gate_b_merge_schedule_with_retry(c)
        except Exception as exc:
            logging.getLogger("orchestrator.worker").warning("gate-b-merge schedule ensure failed: %s", exc)
        if str((c_.get("worker") or {}).get("queue") or "") == "chief-plt":
            try:
                res = await DRC.ensure_debt_reconcile_schedule(c)
                logging.getLogger("orchestrator.worker").info("debt-reconcile schedule ensured: %s", res)
            except Exception as exc:
                logging.getLogger("orchestrator.worker").warning("debt-reconcile schedule ensure failed: %s", exc)
            try:
                dpm_res = await DPM.ensure_daily_pr_schedule(c)
                logging.getLogger("orchestrator.worker").info("daily-pr-management schedule ensured: %s", dpm_res)
            except Exception as exc:
                logging.getLogger("orchestrator.worker").warning("daily-pr-management schedule ensure failed: %s", exc)
        await HM.startup(c, c_)
        await QG.startup(c, c_)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            tasks = [w.run() for w in build_workers(c, c_, ex, serve_architecture_feeds=True)]
            if c_["intake"].get("colocate_on") == c_["worker"]["queue"]:
                tasks.append(_intake_bridge_poller(c, c_))
            await asyncio.gather(*tasks)
    finally:
        if rot:
            rot.stop()


if __name__ == "__main__":
    asyncio.run(main())
