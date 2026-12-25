"""Intake workflows on the dedicated `intake` queue: normalize -> dedupe -> Gherkin lint -> KPI check -> create or link the
Kaneo card -> hand to CardWorkflow -> mirror status back to the origin. IntakePollWorkflow runs one poll round of a source;
ReportWorkflow builds the canonical Report and delivers it through the configured sinks."""
from __future__ import annotations
from datetime import timedelta
from temporalio import workflow
from temporalio.common import RetryPolicy, SearchAttributeKey
from temporalio.exceptions import ChildWorkflowError

with workflow.unsafe.imports_passed_through():
    from . import activities as IA
    from ..workflows import CardWorkflow

PROGRAM = SearchAttributeKey.for_keyword("Program")
CHIEF = SearchAttributeKey.for_keyword("Chief")
RETRY = RetryPolicy(initial_interval=timedelta(seconds=2), backoff_coefficient=2.0, maximum_interval=timedelta(minutes=1), maximum_attempts=4)


def act(fn, *args, minutes=2):
    return workflow.execute_activity(fn, args=list(args), start_to_close_timeout=timedelta(minutes=minutes), retry_policy=RETRY)


@workflow.defn
class IntakeWorkflow:
    def __init__(self):
        self.state, self.steps = "received", []

    @workflow.query
    def status(self) -> dict:
        return {"state": self.state, "steps": [s["step"] for s in self.steps]}

    def _step(self, step, **kw):
        self.steps.append({"step": step, **kw})

    @workflow.run
    async def run(self, inp: dict) -> dict:
        workflow.upsert_search_attributes([PROGRAM.value_set("intake")])
        item = await act(IA.intake_normalize, inp["item"])
        self._step("normalize", id=item["id"], source=item["source"])
        d = await act(IA.intake_dedupe, item, inp.get("actor") or {})
        self._step("dedupe", outcome=d["outcome"])
        if d["outcome"] == "duplicate":
            self.state = "duplicate"
            return self._result(item)
        lint = await act(IA.intake_lint_gherkin, item.get("acceptance", ""))
        self._step("gherkin_lint", ok=lint["ok"], scenarios=lint["scenarios"], errors=lint["errors"])
        kp = await act(IA.intake_check_kpis, item.get("kpis", []))
        self._step("kpi_check", ok=kp["ok"], count=kp["count"], problems=kp["problems"])
        v = await act(IA.intake_validate, item)
        if v["status"] != "ready":
            self.state = "needs_refinement"
            await act(IA.intake_record_status, item["id"], "needs_refinement", v["problems"])
            self._step("needs_refinement", problems=v["problems"])
            m = await act(IA.intake_mirror_status, item, "needs_refinement", {"problems": "; ".join(v["problems"])[:500]})
            self._step("mirror_status", sinks=[x.get("action") for x in m])
            return self._result(item)
        await act(IA.intake_record_status, item["id"], "ready", [])
        if item.get("chief"):
            workflow.upsert_search_attributes([CHIEF.value_set(item["chief"])])
        card = await act(IA.intake_link_card, item)
        self._step("kaneo_card", action=card["action"], card=card["card_key"])
        mode = inp.get("handoff_mode", "record")
        if mode == "child" and card["card_key"]:
            ho = await act(IA.intake_handoff, item, card, "child")
            try:
                res = await workflow.execute_child_workflow(
                    CardWorkflow.run, {"card_key": card["card_key"], "chief": item.get("chief"), "repo": ho.get("repo"),
                                       "mode": "durability", "intention": inp.get("intention", "den-mvp2"),
                                       "stall_seconds": int(inp.get("stall_seconds", 1800)), "max_nudges": int(inp.get("max_nudges", 3))},
                    id=f"card-{card['card_key']}-{item['id'][-8:]}-{workflow.uuid4().hex[:6]}", task_queue=workflow.info().task_queue)
                self._step("handoff", mode="child", card_state=res["state"])
            except ChildWorkflowError as e:
                self._step("handoff", mode="child", error=str(e)[:200])
        elif mode == "start" and card["card_key"]:
            ho = await act(IA.intake_start_card, item, card)
            self._step("handoff", mode="start", action=ho["action"], target_queue=ho["target_queue"], workflow_id=ho["workflow_id"])
        else:
            ho = await act(IA.intake_handoff, item, card, "record")
            self._step("handoff", mode="record", action=ho["action"], target_queue=ho["target_queue"])
        self.state = "handed_off"
        m = await act(IA.intake_mirror_status, item, "handed_off", {"card": card["card_key"] or f"pending ({card['action']})"})
        self._step("mirror_status", sinks=[x.get("action") for x in m])
        return self._result(item)

    def _result(self, item):
        return {"id": item["id"], "state": self.state, "steps": self.steps, "dry_run": True}


@workflow.defn
class IntakePollWorkflow:
    @workflow.run
    async def run(self, a: dict) -> dict:
        src = a["source"]
        workflow.upsert_search_attributes([PROGRAM.value_set("intake-poll")])
        res = await act(IA.intake_poll, src, minutes=10)
        if res.get("skipped"):
            return {"source": src, "items": [], "truncated": False, "skipped": True, "reason": res.get("reason", "")}
        out = []
        for it in res["items"]:     # sequential: bounded load, one child per item, id = item id + content key
            wid = f"intake-{it['id']}-{it['idempotency_key'][:12]}"
            try:
                r = await workflow.execute_child_workflow(IntakeWorkflow.run, {"item": it, "actor": {"user": f"source:{src}", "via": "poll"},
                                                                              **{k: a[k] for k in ("handoff_mode", "stall_seconds", "max_nudges", "intention") if k in a}}, id=wid)
                out.append({"id": it["id"], "state": r["state"]})
            except ChildWorkflowError as e:
                out.append({"id": it["id"], "state": "error", "error": str(e)[:200]})
        await act(IA.intake_commit_cursor, src, res["cursor"])
        return {"source": src, "items": out, "truncated": res["truncated"]}


@workflow.defn
class ReportWorkflow:
    @workflow.run
    async def run(self, a: dict) -> dict:
        workflow.upsert_search_attributes([PROGRAM.value_set("report")])
        rep = await act(IA.report_build, a["audience"], a["identity"], minutes=5)
        res = await act(IA.report_deliver, rep, list(a.get("sinks") or []), a["identity"], minutes=5)
        return {"audience": a["audience"], "generated_at": rep["generated_at"], "deliveries": res,
                "wins": len(rep["wins"]), "risks": len(rep["risks"]), "asks": len(rep["asks"])}


WORKFLOWS = [IntakeWorkflow, IntakePollWorkflow, ReportWorkflow]
