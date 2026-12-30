"""Journey test for PLT-730 (UC-PLT-730 / PLT-FS-730 / PLT-F730):
Trigger -> 15-minute SKIP schedule + child workflow per family -> persisted Postgres result
-> worker restart and deterministic workflow replay -> workflow query without duplicates.

Uses a local isolated Temporal dev server (never agentops) and throwaway Postgres schemas on ah-postgres.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import uuid

from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker


def _five_infra_events() -> list[dict]:
    return [
        {
            "event_id": "j-wf-1",
            "source": "temporal_visibility",
            "family": "PLT",
            "card_key": "PLT-801",
            "workflow_id": "chief-PLT",
            "task_queue": "chief-plt",
            "status": "FAILED",
            "error_type": "ActivityError",
            "message": "postgres unreachable at 10.10.0.5:5432",
            "ts": "2026-12-30T08:01:00Z",
        },
        {
            "event_id": "j-wf-2",
            "source": "temporal_visibility",
            "family": "PLT",
            "card_key": "PLT-802",
            "workflow_id": "chief-PLT",
            "task_queue": "chief-plt",
            "status": "TIMED_OUT",
            "error_type": "TimeoutError",
            "message": "psql unavailable contacting ah-postgres",
            "ts": "2026-12-30T08:02:00Z",
        },
        {
            "event_id": "j-wf-3",
            "source": "temporal_visibility",
            "family": "PLT",
            "card_key": "PLT-803",
            "workflow_id": "chief-PLT",
            "task_queue": "chief-plt",
            "status": "TERMINATED",
            "error_type": "RuntimeError",
            "message": "database unavailable: connection refused to postgres",
            "ts": "2026-12-30T08:03:00Z",
        },
        {
            "event_id": "j-ref-1",
            "source": "routing_ledger",
            "family": "PLT",
            "card_key": "PLT-804",
            "workflow_id": "chief-PLT",
            "task_queue": "chief-plt",
            "status": "refused",
            "error_type": "RoutingLedgerWriteError",
            "message": "routing ledger write failed before dispatch: postgres unreachable",
            "ts": "2026-12-30T08:04:00Z",
        },
        {
            "event_id": "j-ref-2",
            "source": "routing_ledger",
            "family": "PLT",
            "card_key": "PLT-805",
            "workflow_id": "chief-PLT",
            "task_queue": "chief-plt",
            "status": "refused",
            "error_type": "RoutingLedgerWriteError",
            "message": "psql failed: no such container ah-postgres",
            "ts": "2026-12-30T08:05:00Z",
        },
    ]


def test_journey_plt_730_trigger_to_persisted_result_after_restart_and_replay():
    from orchestrator import debt_escalation as DE
    from orchestrator import root_cause_diagnosis as RCD

    suffix = uuid.uuid4().hex[:8]
    diag_schema = f"root_cause_diagnosis_t{suffix}"
    debt_schema = f"rcd_debt_t{suffix}"

    diag_admin = RCD.PgDiagnosisStore(schema=diag_schema, user=RCD.admin_user())
    diag_admin.ensure_schema()
    diag_admin.grant_writer(diag_schema)
    diag_store = RCD.PgDiagnosisStore(schema=diag_schema)

    debt_cfg = {
        "release": {
            "store": "pg",
            "pg_container": diag_admin.container,
            "pg_db": diag_admin.db,
            "pg_user": RCD.admin_user(),
            "schema": debt_schema,
        }
    }
    debt_store = DE.PgDebtStore(debt_cfg)
    debt_store.ensure_schema()

    events = _five_infra_events()
    tq = f"journey-plt-730-{suffix}"
    wf_id = f"/plt/orchestrator-diagnosis/uc-plt-730/mvp-1/root-cause-diagnosis/v01/journey-{suffix}"

    RCD.set_diagnosis_runtime_hooks(
        store=diag_store,
        debt_store=debt_store,
        event_collector=lambda fam, since_ts=None: list(events) if fam == "PLT" else [],
    )

    async def _run():
        async with await WorkflowEnvironment.start_local() as env:
            # 1. Register search attributes BEFORE creating the 15-minute SKIP schedule
            sched_res = await RCD.ensure_root_cause_diagnosis_schedule(
                env.client,
                env_cfg={
                    "schedule_id": f"root-cause-diagnosis-15m-{suffix}",
                    "interval_s": 900,
                    "overlap_policy": "SKIP",
                    "namespace": env.client.namespace,
                    "task_queue": tq,
                    "paused": False,
                    "families": ("PLT",),
                },
            )
            assert sched_res["interval_s"] == 900
            assert sched_res["overlap_policy"] == "SKIP"

            # 2. First worker runs the normal workflow entry point and processes all 5 events
            ex1 = concurrent.futures.ThreadPoolExecutor(max_workers=4)
            async with Worker(
                env.client,
                task_queue=tq,
                workflows=RCD.WORKFLOWS,
                activities=RCD.ACTIVITIES,
                activity_executor=ex1,
            ):
                handle = await env.client.start_workflow(
                    RCD.RootCauseDiagnosisWorkflow.run,
                    {
                        "families": ["PLT"],
                        "window_id": "2026-12-30T08:15:00Z",
                        "continuous": True,
                        "upsert_sa": True,
                    },
                    id=wf_id,
                    task_queue=tq,
                )
                first_summary = {}
                for _ in range(200):
                    first_summary = await handle.query(RCD.RootCauseDiagnosisWorkflow.diagnosis_summary)
                    if first_summary.get("groups"):
                        break
                    await asyncio.sleep(0.05)
                assert first_summary.get("groups"), first_summary
                desc = await handle.describe()
                hist = await handle.fetch_history()

            # 3. Worker restarted: replay recorded history deterministically AND query via a brand-new Worker
            await Replayer(workflows=RCD.WORKFLOWS).replay_workflow(hist)

            ex2 = concurrent.futures.ThreadPoolExecutor(max_workers=4)
            async with Worker(
                env.client,
                task_queue=tq,
                workflows=RCD.WORKFLOWS,
                activities=RCD.ACTIVITIES,
                activity_executor=ex2,
            ):
                handle2 = env.client.get_workflow_handle(wf_id)
                # Trigger a second scan with the exact same events after restart: must NOT duplicate!
                await handle2.signal(RCD.RootCauseDiagnosisWorkflow.trigger_scan, {"window_id": "2026-12-30T08:30:00Z"})
                for _ in range(200):
                    after_summary = await handle2.query(RCD.RootCauseDiagnosisWorkflow.diagnosis_summary)
                    if after_summary.get("scan_count", 0) >= 2:
                        break
                    await asyncio.sleep(0.05)
                await handle2.signal(RCD.RootCauseDiagnosisWorkflow.stop, {})
                final_out = await handle2.result()

            return first_summary, after_summary, final_out, desc, hist

    try:
        first_summary, after_summary, final_out, desc, hist = asyncio.run(_run())

        # Assert 1 diagnostic group containing all 5 events and 1 remediation without duplicates
        assert len(after_summary["groups"]) == 1
        grp = after_summary["groups"][0]
        assert grp["classification"] == "infrastructure"
        assert grp["root_cause_key"] == "infrastructure:postgres-unavailable"
        assert grp["occurrence_count"] == 5
        assert grp["responsible_role"] == "platform-sre"
        assert grp["remediation_debt_id"].startswith("DEBT-PLT-")

        # Persisted in Postgres (diagnosis tables + existing debt_ledger) without duplicates
        pg_groups = diag_store.list_groups(family="PLT")
        assert len(pg_groups) == 1
        assert pg_groups[0]["occurrence_count"] == 5
        assert pg_groups[0]["remediation_debt_id"] == grp["remediation_debt_id"]
        wm = diag_store.get_watermark("PLT")
        assert wm is not None and wm["last_window_id"] == "2026-12-30T08:30:00Z"

        pg_debts = debt_store.open_debt_for(family="PLT")
        assert len(pg_debts) == 1
        assert pg_debts[0]["debt_id"] == grp["remediation_debt_id"]

        # Temporal search attributes show cause and responsible role
        sa = desc.search_attributes
        assert list(sa.get("DiagnosticCause") or []) == ["infrastructure:postgres-unavailable"], dict(sa)
        assert list(sa.get("DiagnosticRole") or []) == ["platform-sre"], dict(sa)

        # Concise memo recorded on workflow
        assert any(e.HasField("workflow_properties_modified_event_attributes") for e in hist.events)
        assert final_out["scan_count"] >= 2
    finally:
        RCD.clear_diagnosis_runtime_hooks()
        diag_admin.drop_test_schema()
        debt_store._psql([], f"drop schema if exists {debt_schema} cascade;")
