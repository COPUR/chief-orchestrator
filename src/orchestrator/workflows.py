"""Temporal workflows: ChiefWorkflow (long-lived, continue-as-new, WIP cap), CardWorkflow
(card lifecycle), child programs (TDD gate, Security, Policy) and a Sweep for Schedules."""
from __future__ import annotations
import asyncio
import json
from datetime import timedelta
from temporalio import workflow
from temporalio.exceptions import ChildWorkflowError
from temporalio.common import RetryPolicy, SearchAttributeKey
from temporalio.exceptions import ApplicationError

with workflow.unsafe.imports_passed_through():
    from . import activities as A
    from . import config as _config
    from . import debt_escalation as DE
    from . import mergegates as MG
    from . import vm_dispatch as VMD
    from . import model_routing as MR
    from . import agent_economics_ledger as AEL
    from .sweep import select_prs, is_report_only, merge_report_only, findings_summary

CHIEF = SearchAttributeKey.for_keyword("Chief")
CARD = SearchAttributeKey.for_keyword("CardKey")
MVP = SearchAttributeKey.for_keyword("Mvp")
STATE = SearchAttributeKey.for_keyword("CardState")
KPI = SearchAttributeKey.for_keyword("KpiStatus")
SEC = SearchAttributeKey.for_keyword("SecurityStatus")
PROGRAM = SearchAttributeKey.for_keyword("Program")
COV = SearchAttributeKey.for_float("Coverage")
VIOL = SearchAttributeKey.for_int("Violations")
CVE = SearchAttributeKey.for_int("CveHighCritical")
NUDGES = SearchAttributeKey.for_int("StallNudges")

RETRY = RetryPolicy(initial_interval=timedelta(seconds=2), backoff_coefficient=2.0,
                    maximum_interval=timedelta(minutes=1), maximum_attempts=4)


def act(fn, *args, minutes=10, heartbeat=None, retry_policy=None):
    return workflow.execute_activity(fn, args=list(args), start_to_close_timeout=timedelta(minutes=minutes),
                                     heartbeat_timeout=timedelta(seconds=heartbeat) if heartbeat else None,
                                     retry_policy=retry_policy or RETRY)


async def _program(name: str, fn, args, heartbeat=None):
    workflow.upsert_search_attributes([PROGRAM.value_set(name)])
    res = await act(fn, *args, minutes=20, heartbeat=heartbeat)
    workflow.upsert_search_attributes([VIOL.value_set(len(res.get("violations", [])))])
    return res


@workflow.defn
class TddGateProgram:
    @workflow.run
    async def run(self, a: dict) -> dict:
        res = await _program("tdd-gate", A.tdd_gate, [a["chief"], a["repo"], a["snap"], a["intention"]])
        m = res["metrics"]
        sa = [KPI.value_set(m.get("kpi_status", "undefined"))]
        if m.get("coverage_lines") is not None:
            sa.append(COV.value_set(float(m["coverage_lines"])))
        workflow.upsert_search_attributes(sa)
        return res


@workflow.defn
class SecurityProgram:
    @workflow.run
    async def run(self, a: dict) -> dict:
        res = await _program("security", A.security_scan, [a["chief"], a["repo"], a["snap"]], heartbeat=300)
        zs = await act(A.zerosec_scan, a["chief"], a["repo"], a["snap"], minutes=20, heartbeat=300)
        res["violations"] = res["violations"] + zs["violations"]
        res["metrics"]["zerosec"] = zs["metrics"]
        res["ok"] = res["ok"] and zs["ok"]
        cve = int(res["metrics"]["cve"]["new_count"]) + int(zs["metrics"].get("sbom", {}).get("new_high_critical", 0))
        workflow.upsert_search_attributes([SEC.value_set("clean" if res["ok"] else "blocked"), CVE.value_set(cve),
                                           VIOL.value_set(len(res["violations"]))])
        return res


@workflow.defn
class PolicyProgram:
    @workflow.run
    async def run(self, a: dict) -> dict:
        return await _program("policy", A.policy_gate, [a["chief"], a["repo"], a["snap"]])


@workflow.defn
class CardWorkflow:
    def __init__(self):
        self.steps, self.state, self.report, self.nudges, self.approved_by_human = [], "new", None, 0, None
        self.aborted = False

    # -------- Queries / Updates / Signals
    @workflow.query
    def status(self) -> dict:
        return {"state": self.state, "steps": [s["step"] for s in self.steps], "nudges": self.nudges}

    @workflow.update
    async def chief_report(self, rep: dict) -> dict:
        self.report = rep
        return {"accepted": True, "state": self.state}

    @chief_report.validator
    def _validate_report(self, rep: dict) -> None:
        if not isinstance(rep, dict) or not ({"pr", "note"} & rep.keys()):
            raise ValueError("chief_report needs pr or note")

    @workflow.signal
    def human_approval(self, who: str) -> None:
        self.approved_by_human = who

    @workflow.signal
    def abort(self, why: str) -> None:
        self.aborted = True

    @workflow.signal
    def progress(self, rep: dict) -> None:
        self._step("chief_progress", report=rep)

    @workflow.signal
    def card_changed(self, info: dict) -> None:
        self._step("card_changed", info=info)

    def _set(self, state):
        self.state = state
        workflow.upsert_search_attributes([STATE.value_set(state)])

    def _step(self, step, **kw):
        self.steps.append({"step": step, **kw})

    async def _wait_for_report(self, inp):
        stall = inp.get("stall_seconds", 1800); mx = inp.get("max_nudges", 3)
        while self.report is None and not self.aborted:
            try:
                await workflow.wait_condition(lambda: self.report is not None or self.aborted,
                                              timeout=timedelta(seconds=stall))
            except asyncio.TimeoutError:
                self.nudges += 1
                workflow.upsert_search_attributes([NUDGES.value_set(self.nudges)])
                await act(A.nudge, inp["chief"], inp["card_key"], self.nudges, minutes=2)
                if self.nudges >= mx:
                    await act(A.escalate, inp["chief"], inp["card_key"], f"stalled after {self.nudges} nudges", minutes=2)
                    self._set("blocked")
                    return False
        self._step("chief_report", report=self.report)
        return not self.aborted

    async def _live_dispatch(self, inp, card, spec) -> bool:
        """Live (the owner, 9 Dec 2026 15:31/15:34/15:35): only a registered, healthy chief gets the card; it pulls it with
        next_work. While waiting for its report the chief's heartbeat is checked every health_check_s; a lapsed chief's
        card returns to the queue (escalation recorded) and is dispatched again to the next healthy chief."""
        chief, key = inp["chief"], inp["card_key"]
        check, wait = timedelta(seconds=int(inp.get("health_check_s", 120))), timedelta(seconds=int(inp.get("requeue_wait_s", 300)))
        wid, escalated = workflow.info().workflow_id, False
        while not self.aborted:
            sel = await act(A.chief_select, chief, minutes=1)
            if not sel.get("chief_id"):
                if not escalated:
                    await act(A.escalate, chief, key, "no registered healthy chief for this family; card queued", minutes=1)
                    escalated = True
                self._set("queued")
                try:
                    await workflow.wait_condition(lambda: self.aborted, timeout=wait)
                except asyncio.TimeoutError:
                    pass
                continue
            self._set("dispatched")
            d = await act(A.dispatch_live, chief, card, spec, sel, wid, minutes=5)
            self._step("dispatch", action=d["action"], chief_id=sel["chief_id"], kaneo=d.get("kaneo", {}))
            if d["action"] != "dispatched":
                continue
            self._set("waiting_chief")
            while self.report is None and not self.aborted:
                try:
                    await workflow.wait_condition(lambda: self.report is not None or self.aborted, timeout=check)
                except asyncio.TimeoutError:
                    h = await act(A.chief_health, sel["chief_id"], minutes=1)
                    if not h["healthy"]:
                        await act(A.requeue, chief, key, sel["chief_id"], "heartbeat lapsed", minutes=1)
                        self._step("requeued", chief_id=sel["chief_id"], reason="heartbeat lapsed")
                        self._set("queued")
                        break
            if self.report is not None:
                self._step("chief_report", report=self.report)
                return True
        return False

    @workflow.run
    async def run(self, inp: dict) -> dict:
        chief, repo, dry = inp["chief"], inp["repo"], True  # Phase 0: always dry run, unless the family is live (below)
        live = bool(workflow.patched("live-dispatch-v1") and inp.get("live") is True and not inp.get("dry_run"))
        workflow.upsert_search_attributes([CHIEF.value_set(chief), CARD.value_set(inp["card_key"]),
                                           MVP.value_set(inp.get("mvp", "veri-yok"))])
        self._set("spec")
        card = await act(A.kaneo_card, inp["card_key"], minutes=2)
        self._step("kaneo_card", status=card["status"], title=card["title"][:120])
        spec = await act(A.render_spec, card, inp.get("intention", "den-mvp2"), minutes=2)
        self._step("spec", dir=spec["dir"], kpis=len(spec["kpis"]))
        if live:
            if not await self._live_dispatch(inp, card, spec):
                return self._result()
            pr = self.report.get("pr")
            if pr is None:
                await act(A.escalate, chief, inp["card_key"], "chief completed without a pull request; review needed", minutes=1)
                self._set("reported_no_pr")
                return self._result()
        else:
            self._set("dispatched")
            d = await act(A.dispatch, chief, card, spec, dry, minutes=5, heartbeat=60)
            self._step("dispatch", action=d["action"], gui_lock=d["gui_lock"])
            pr = inp.get("pr")
        if not live and (inp.get("mode") == "durability" or pr is None):
            self._set("waiting_chief")
            ok = await self._wait_for_report(inp)
            if inp.get("mode") == "durability" or not ok:
                if ok:
                    self._set("done_dry_run")
                return self._result()
            pr = self.report.get("pr")
        self._set("pr_watch")
        snap = await act(A.pr_snapshot, chief, repo, pr, minutes=3)
        self._step("pr_watch", pr=pr, head=snap["head"], state=snap["state"], gh_identity=snap["gh_identity"])
        ci = await act(A.evaluate_ci, snap, chief, minutes=1)
        self._step("ci_green", ok=ci["ok"], total=ci["total"], failing=ci["failing"])
        ap = await act(A.evaluate_approvals, snap, chief, minutes=1)
        self._step("architect_approvals", ok=ap["ok"], roles=ap["approved_roles"])
        self._set("gating")
        if workflow.patched("release-replay-v1") and inp.get("mode") == "replay":
            snap = {**snap, "replay": True}   # a replayed historical PR predates the release rules: recorded, not enforced
        a = {"chief": chief, "repo": repo, "snap": snap, "intention": inp.get("intention", "den-mvp2")}
        wid = workflow.info().workflow_id
        tdd, sec, pol = await asyncio.gather(
            workflow.execute_child_workflow(TddGateProgram.run, a, id=f"{wid}-tdd"),
            workflow.execute_child_workflow(SecurityProgram.run, a, id=f"{wid}-sec"),
            workflow.execute_child_workflow(PolicyProgram.run, a, id=f"{wid}-pol"))
        self._step("tdd_gate", ok=tdd["ok"], violations=tdd["violations"], metrics=tdd["metrics"])
        self._step("security", ok=sec["ok"], violations=sec["violations"], metrics=sec["metrics"])
        self._step("policy", ok=pol["ok"], violations=pol["violations"])
        kpi = tdd["metrics"].get("kpi_status", "undefined")
        self.kpi_status, self.kpis = kpi, tdd["metrics"].get("kpis", [])
        cov = tdd["metrics"].get("coverage_lines")
        sa = [KPI.value_set(kpi), SEC.value_set("clean" if sec["ok"] else "blocked"),
              CVE.value_set(int(sec["metrics"]["cve"]["new_count"])),
              VIOL.value_set(len(tdd["violations"]) + len(sec["violations"]) + len(pol["violations"]))]
        if cov is not None:
            sa.append(COV.value_set(float(cov)))
        workflow.upsert_search_attributes(sa)
        verdicts = {"ci": ci["ok"], "approvals": ap["ok"], "tdd": tdd["ok"], "security": sec["ok"], "policy": pol["ok"],
                    "coverage>=85": cov is not None and cov >= 85.0}
        if workflow.patched("human-approval-optional-v1") and inp.get("require_human"):
            await workflow.wait_condition(lambda: self.approved_by_human is not None, timeout=timedelta(days=2))
        if live:
            gates = MG.merge_gates(ci, ap, tdd, sec, pol)
            mx = await act(A.merge_execute, chief, repo, snap, gates, minutes=6)
            self._step("merge_execute", action=mx["action"], head=snap["head"], blocking=mx["blocking"])
            if mx["action"] != "merged":
                await act(A.escalate, chief, inp["card_key"], f"merge blocked: {mx['blocking'] or mx['action']}", minutes=1)
                self._set("blocked")
                return self._result()
            kd = await act(A.kaneo_done_live, card, chief, minutes=2)
            self._step("kaneo_done", action=kd["action"], card=kd["card"])
            self._set("done")
            return self._result()
        md = await act(A.merge_decision, chief, repo, snap, verdicts, dry, minutes=1)
        self._step("merge_decision", action=md["action"], head=snap["head"], blocking=md["blocking"])
        if md["action"] != "would_merge":
            await act(A.escalate, chief, inp["card_key"], f"merge blocked: {md['blocking']}", minutes=1)
            self._set("blocked")
            return self._result()
        kd = await act(A.kaneo_done, card, dry, minutes=1)
        self._step("kaneo_done", action=kd["action"], card=kd["card"])
        self._set("done_dry_run")
        return self._result()

    def _result(self):
        return {"state": self.state, "steps": self.steps, "nudges": self.nudges, "bot_involved": False,
                "kpi_status": getattr(self, "kpi_status", "n/a"), "kpis": getattr(self, "kpis", [])}


_MISSING_TIER_REFUSAL = "missing or unknown routed capability_tier"


def _priority_order_name(card: dict) -> str | None:
    """Intake filename of a prioritized stalled backlog order; pure, so replay is deterministic."""
    name = str(card.get("order_path") or "").rsplit("/", 1)[-1]
    return name if name.startswith("00-p0-stalled-") else None


# Trigger rollover before TemporalChangeVersion reaches its 2048-byte limit,
# leaving room for cards that are already running.
CHIEF_PATCH_ROLLOVER_BYTES = 1536


@workflow.defn
class ChiefWorkflow:
    """Long-lived per-chief loop: WIP-capped child CardWorkflows; continue-as-new keeps history small."""
    def __init__(self):
        self.queue, self.running, self.done, self.vm_dispatches, self.recoveries = [], 0, 0, [], []
        self._vm_cfg = None
        self._routing: dict = {}
        self._stable_patches = False
        self._rollover_to_stable_patches = False
        self._patch_ids: set[str] = set()
        self._auto_rollover_checks = 0

    @workflow.signal
    def rollover_to_stable_patches(self) -> None:
        # Recorded in history, so the rollover point is deterministic on replay.
        if not self._stable_patches:
            self._rollover_to_stable_patches = True

    @workflow.query
    def patch_id_mode(self) -> str:
        return "stable" if self._stable_patches else "legacy"

    def _card_patch(self, prefix: str) -> bool:
        # Legacy runs keep the exact per-card checks their history recorded.
        # Stable runs record each patch once for the whole run.
        if getattr(self, "_stable_patches", False):
            return self._patched(f"{prefix}-stable")
        return self._patched(f"{prefix}-{getattr(self, '_card_sequence', 0)}")

    def _patched(self, patch_id: str) -> bool:
        # Track only recorded patches; false means the marker was absent during replay.
        result = workflow.patched(patch_id)
        if result:
            if not hasattr(self, "_patch_ids"):
                self._patch_ids = set()
            self._patch_ids.add(patch_id)
        return result

    def _legacy_patch_budget_reached(self) -> bool:
        if getattr(self, "_stable_patches", False):
            return False
        ids = getattr(self, "_patch_ids", ())
        # JSON array encoding matches the TemporalChangeVersion visibility attribute.
        size = 2 + sum(len(json.dumps(p).encode("utf-8")) for p in ids) + max(0, len(ids) - 1)
        return size >= CHIEF_PATCH_ROLLOVER_BYTES

    def _maybe_auto_rollover(self) -> None:
        if self._rollover_to_stable_patches or not self._legacy_patch_budget_reached():
            return
        # Historical runs may already have exceeded this budget before the upgrade.
        # Distinct checks let such a run enable rollover when it reaches live execution.
        # Only the check that enables rollover records a marker.
        n = self._auto_rollover_checks
        self._auto_rollover_checks = n + 1
        if self._patched(f"chief-auto-rollover-v1-{n}"):
            self._rollover_to_stable_patches = True

    @workflow.query
    def current_routing(self) -> dict:
        return dict(getattr(self, "_routing", {}) or {})

    @workflow.signal
    def enqueue(self, card: dict) -> None:
        self.queue.append(card)

    @workflow.query
    def board(self) -> dict:
        waiting = list(getattr(self, "_priority_waiting", []))
        queued = [c["card_key"] for c in waiting + list(self.queue)]
        out = {"queued": queued, "running": self.running - len(waiting), "done": self.done,
               "vm_dispatches": list(self.vm_dispatches), "recoveries": list(self.recoveries)}
        if waiting:
            out["priority_waiting"] = {
                "card_key": waiting[0]["card_key"],
                "tier": getattr(self, "_priority_waiting_tier", ""),
            }
        return out

    def _active_running(self) -> int:
        return self.running - len(getattr(self, "_priority_waiting", []))

    async def _run_card(self, c, chief):
        original_card = dict(c)
        priority_card_seq = getattr(self, "_card_sequence", 0) + 1
        # self.running is incremented by the caller BEFORE this task is scheduled, so the WIP cap cannot race.
        use_recovery_v1 = self._patched("chief-workflow-failure-recovery-v1") if workflow.in_workflow() else True
        if workflow.in_workflow():
            # Temporal memoizes a patch id for the whole workflow. Long-lived chiefs whose first
            # card predates v1 therefore need a distinct patch id for each later card.
            seq = getattr(self, "_card_sequence", 0) + 1
            self._card_sequence = seq
            if not use_recovery_v1:
                use_recovery_v1 = self._card_patch("chief-card-failure-recovery-v2")
        completed_ok = False
        vm_cfg = self._vm_cfg if self._vm_cfg is not None else _config.cfg()
        vm_enabled = bool((vm_cfg.get("vm_dispatch") or {}).get("enabled"))
        record_routing_v1 = False
        if workflow.in_workflow() and vm_enabled:
            # Temporal memoizes a patch id for the whole run. Long-lived chief runs replayed after this
            # deploy evaluate a run-wide id during replay (marker absent -> false) and keep false for every
            # later card, so each card gets its own patch id (same pattern as chief-card-failure-recovery-v2).
            record_routing_v1 = self._card_patch("chief-dispatch-routing-ledger-v1")
        routing_refused = False
        try:
            if vm_enabled and record_routing_v1:
                try:
                    rec = await workflow.execute_activity(
                        "routing_record_dispatch",
                        {
                            "family": chief,
                            "card_key": c.get("card_key", ""),
                            "attempt_key": c.get("attempt_key", ""),
                            "order_path": c.get("order_path", ""),
                            "capability_tier": c.get("capability_tier", ""),
                            "routing_decision": c.get("routing_decision"),
                            "role": c.get("role") or "implementer",
                            "repo": c.get("repo") or "",
                            **({"band": c["band"]} if c.get("band") else {}),
                            **({"debt_ids": list(c["debt_ids"])} if c.get("debt_ids") else {}),
                        },
                        start_to_close_timeout=timedelta(seconds=60),
                        schedule_to_close_timeout=timedelta(seconds=90),
                        retry_policy=RetryPolicy(maximum_attempts=2, initial_interval=timedelta(seconds=1)),
                    )
                except Exception as exc:
                    rec = {"ok": False, "reason": "routing_record_failed"}
                    cause_txt = str(exc)
                    _c = getattr(exc, "cause", None) or exc.__cause__
                    _depth = 0
                    while _c is not None and _depth < 5:
                        cause_txt += " | " + str(_c)
                        _c = getattr(_c, "cause", None) or _c.__cause__
                        _depth += 1
                    if (
                        "not registered" in cause_txt
                        or "NotFoundError" in cause_txt
                        or not workflow.in_workflow()
                        or "Not in workflow" in cause_txt
                        or "workflow event loop" in cause_txt
                    ):
                        # A worker that does not host the routing activity cannot record here; the dispatch
                        # activity itself still persists the ledger row fail-closed before agy starts.
                        rec = {"ok": False, "unrecorded_here": True, "reason": "routing_record_dispatch not registered"}
                    else:
                        rec = {"ok": False, "reason": f"routing_ledger_write_failed: {type(exc).__name__}: {cause_txt[:160]}"}
                if isinstance(rec, dict) and rec.get("unrecorded_here"):
                    pass
                elif not isinstance(rec, dict) or not rec.get("ok"):
                    routing_refused = True
                    reason = str((rec or {}).get("reason") if isinstance(rec, dict) else "routing record missing")
                    self.recoveries.append(
                        {
                            "action": "routing_record_refused",
                            "family": chief,
                            "card_key": c.get("card_key", ""),
                            "reason": reason[:240],
                            "family_idle": False,
                        }
                    )
                    self.vm_dispatches.append(
                        {"card_key": c.get("card_key", ""), "status": "refused", "reason": "routing_record_not_persisted"}
                    )
                    try:
                        await workflow.execute_activity(
                            "routing_record_refusal_debt",
                            {
                                "family": chief,
                                "card_key": c.get("card_key", ""),
                                "attempt_key": c.get("attempt_key", ""),
                                "repo": c.get("repo") or "",
                                "reason": reason[:240],
                            },
                            start_to_close_timeout=timedelta(seconds=30),
                            retry_policy=RetryPolicy(maximum_attempts=2),
                        )
                    except Exception:
                        pass
                    if (
                        _MISSING_TIER_REFUSAL in reason or "MissingCapabilityTierError" in reason
                    ) and self._card_patch("chief-predispatch-missing-tier-v1"):
                        # The pre-dispatch routing step refused an unscorable card: request order re-authoring once.
                        try:
                            rescored = await workflow.execute_activity(
                                "rescore_unrouted_card",
                                {"family": chief, "card": dict(c)},
                                start_to_close_timeout=timedelta(seconds=60),
                                retry_policy=RetryPolicy(maximum_attempts=2),
                            )
                        except Exception as exc:
                            self.recoveries.append(
                                {"action": "reauthor_request_failed", "family": chief,
                                 "card_key": c.get("card_key", ""), "reason": type(exc).__name__}
                            )
                        else:
                            if isinstance(rescored, dict) and rescored.get("action") == "reauthor":
                                self.recoveries.append(
                                    {"action": "sent_for_reauthoring", "family": chief, "card_key": c.get("card_key", ""),
                                     "reason": "missing capability tier and no scored band; order re-authoring requested"}
                                )
                                self.vm_dispatches.append(
                                    {"card_key": c.get("card_key", ""), "status": "sent_for_reauthoring",
                                     "reason": "missing_capability_tier_unscorable"}
                                )
                            elif (
                                isinstance(rescored, dict) and rescored.get("action") == "scored"
                                and isinstance(rescored.get("routing_decision"), dict)
                                and int(c.get("recovery_attempt") or 0) < 1
                            ):
                                self.queue.append(
                                    {**c, "recovery_attempt": int(c.get("recovery_attempt") or 0) + 1,
                                     "attempt_key": f"{c.get('attempt_key') or c.get('card_key')}:rescore-1",
                                     "routing_decision": rescored["routing_decision"]}
                                )
                else:
                    decision = dict(rec.get("decision") or {})
                    self._routing = decision
                    MR._upsert_routing_search_attributes(decision)
                    workflow.upsert_memo({"routing_decision": dict(rec.get("memo") or decision)})
                    c = {**c, "routing_decision": decision}
            if vm_enabled and routing_refused:
                # Fail closed: no agy start without a persisted routing record. The refusal is already
                # recorded as gate debt for the family's next work item; the loop continues (never idle).
                pass
            elif vm_enabled:
                call_cfg = vm_cfg
                # Only activity input changes here; command order and types remain replay-compatible.
                if c.get("routing_decision") is not None:
                    call_cfg = {
                        **vm_cfg,
                        "vm_dispatch": {**(vm_cfg.get("vm_dispatch") or {}), "routing_decision": c["routing_decision"]},
                    }
                vmd_args = [
                    call_cfg,
                    chief,
                    c["order_path"],
                    c.get("card_key", ""),
                    c.get("attempt_key", ""),
                    c.get("conversation_id"),
                    c.get("task_id", ""),
                ]
                if c.get("capability_tier"):
                    vmd_args.append(c["capability_tier"])
                if use_recovery_v1:
                    outcome = await act(
                        VMD.dispatch_vm_chief_order,
                        *vmd_args,
                        minutes=50,
                        retry_policy=RetryPolicy(maximum_attempts=1),
                    )
                    if isinstance(outcome, dict) and str(outcome.get("status") or "").lower() in ("failed", "timeout", "error"):
                        raise RuntimeError(f"dispatch_failed:{outcome.get('status')}:{outcome.get('reason', '')}")
                else:
                    outcome = await act(
                        VMD.dispatch_vm_chief_order,
                        *vmd_args,
                        minutes=50,
                    )
                if (
                    isinstance(outcome, dict)
                    and str(outcome.get("status") or "").lower() == "disk_hold_wait"
                    and workflow.in_workflow()
                    and self._patched("tier3-disk-hold-wait-v1")
                ):
                    self.recoveries.append(
                        {
                            "action": "disk_hold_wait",
                            "family": chief,
                            "card_key": c.get("card_key", ""),
                            "reason": outcome.get("reason", "tier3_disk_emergency_hold"),
                        }
                    )
                    return
                if (
                    isinstance(outcome, dict)
                    and str(outcome.get("status") or "").lower() == "quota_wait"
                    and self._patched("quota-floor-wait-v1")
                ):
                    self.recoveries.append({
                        "action": "quota_floor_wait",
                        "family": chief,
                        "card_key": c.get("card_key", ""),
                        "reason": outcome.get("reason", ""),
                        "bucket": outcome.get("bucket"),
                    })
                    # Historical quota waits recorded before the release change slept for
                    # five minutes and requeued the card. Preserve those commands on replay.
                    # Each card gets its own patch id because Temporal memoizes patch ids.
                    if workflow.in_workflow() and not self._card_patch("chief-quota-wait-release-v2"):
                        await workflow.sleep(timedelta(minutes=5))
                        self.queue.append({**c, "quota_waited_seconds": int(c.get("quota_waited_seconds") or 0) + 300})
                        return
                    # Keep a prioritized stalled T1/T2 card at the front of this chief's queue
                    # while the RED pace keeper refuses it. Every retry goes through the same
                    # scored routing and quota governor.
                    decision_now = c.get("routing_decision") if isinstance(c.get("routing_decision"), dict) else {}
                    floored_now = bool(
                        original_card.get("debt_ids")
                        or decision_now.get("debt_escalation")
                        or decision_now.get("escalated")
                        or int(decision_now.get("rework_round") or 0) > 0
                    )
                    if (
                        workflow.in_workflow()
                        and _priority_order_name(original_card)
                        and not floored_now
                        and str(outcome.get("tier") or "").upper() in ("T1", "T2")
                        and str(outcome.get("reason") or "").startswith("pace_")
                        and not getattr(self, "_priority_waiting", [])
                        and (
                            self._card_patch("chief-stalled-priority-retain-v1")
                            # Stable patch ids are memoized across the run. A long-lived chief
                            # replays earlier priority attempts without that marker, so each
                            # card gets a distinct id for the live transition.
                            or self._patched(f"chief-stalled-priority-retain-v2-{priority_card_seq}")
                        )
                    ):
                        waiting_now = {**original_card, "quota_waited_seconds": int(original_card.get("quota_waited_seconds") or 0) + 300}
                        self._priority_waiting = [waiting_now]
                        self._priority_waiting_tier = str(outcome.get("tier") or "").upper()
                        try:
                            await workflow.sleep(timedelta(minutes=5))
                        finally:
                            self._priority_waiting = []
                            self._priority_waiting_tier = ""
                        key = str(original_card.get("card_key") or "").upper()
                        self.queue = [q for q in self.queue if str(q.get("card_key") or "").upper() != key]
                        self.queue.insert(0, waiting_now)
                        return
                    # Do not keep the floored card on the chief queue. The feed retries it
                    # later and, meanwhile, can feed non-floored T1/T2 work.
                    return
                self.vm_dispatches.append(outcome)
                completed_ok = True
            else:
                await workflow.execute_child_workflow(CardWorkflow.run, {**c, "chief": chief}, id=f"card-{c['card_key']}-{workflow.uuid4().hex[:6]}")
                completed_ok = True
        except Exception as exc:
            if not use_recovery_v1:
                # Legacy replay path: a detached task's refusal must not surface as an unretrieved task exception
                # on every worker restart. Record it once; no new commands, so replay stays deterministic.
                legacy_txt = str(exc) + str(getattr(exc, "cause", "") or "")
                if "missing or unknown routed capability_tier" in legacy_txt or "MissingCapabilityTierError" in legacy_txt:
                    self.vm_dispatches.append(
                        {"card_key": c.get("card_key", ""), "status": "refused", "reason": "missing_capability_tier"}
                    )
                    return
                raise
            err_txt = str(exc)
            cause_txt_q = str(getattr(exc, "cause", "") or "")
            if (
                vm_enabled
                and workflow.in_workflow()
                and self._patched("quota-backoff-v1")
                and any(
                    tok in (err_txt + cause_txt_q).lower()
                    for tok in ("quotaexceedederror", "quota_backoff", "resource_exhausted", "429")
                )
            ):
                quota_backoffs = int(c.get("quota_backoff_count") or 0)
                if quota_backoffs < 3:
                    self.recoveries.append(
                        {
                            "action": "quota_backoff",
                            "family": chief,
                            "card_key": c.get("card_key", ""),
                            "quota_backoff_count": quota_backoffs + 1,
                            "reason": "quota_or_429_wait_for_band_reeval",
                        }
                    )
                    await workflow.sleep(timedelta(minutes=5))
                    requeued = {
                        **c,
                        "quota_backoff_count": quota_backoffs + 1,
                        "attempt_key": f"{c.get('attempt_key') or c.get('card_key')}:qbo-{quota_backoffs + 1}",
                    }
                    requeued.pop("routing_decision", None)
                    self.queue.append(requeued)
                    return
                self.vm_dispatches.append(
                    {"card_key": c.get("card_key", ""), "status": "quota_backoff_exhausted", "reason": err_txt[:200]}
                )
                return
            recovery_attempt = int(c.get("recovery_attempt") or 0)
            max_recoveries = int((vm_cfg.get("vm_dispatch") or {}).get("max_recovery_attempts", 2))
            if vm_enabled and recovery_attempt < max_recoveries:
                is_bad_input = any(tok in err_txt.lower() for tok in ("unmapped", "invalid_spec", "missing_card", "bad_input"))
                resolved_band = DE.resolve_recovery_band(c)
                cause_txt = str(getattr(exc, "cause", "") or "")
                missing_tier = "missing or unknown routed capability_tier" in (err_txt + cause_txt) or (
                    "MissingCapabilityTierError" in (err_txt + cause_txt)
                )
                if (
                    missing_tier
                    and not is_bad_input
                    and workflow.in_workflow()
                    and self._card_patch("chief-missing-tier-reauthor-v2")
                ):
                    # Dispatch already tried to re-score; an unscorable card goes to order re-authoring once.
                    rescored = await workflow.execute_activity(
                        "rescore_unrouted_card",
                        {"family": chief, "card": dict(c)},
                        start_to_close_timeout=timedelta(seconds=60),
                        retry_policy=RetryPolicy(maximum_attempts=2),
                    )
                    if isinstance(rescored, dict) and rescored.get("action") == "scored" and isinstance(
                        rescored.get("routing_decision"), dict
                    ):
                        self.recoveries.append(
                            {"action": "rescored_missing_tier", "family": chief, "card_key": c.get("card_key", ""),
                             "band": rescored.get("band"), "band_source": rescored.get("band_source")}
                        )
                        self.queue.append(
                            {
                                **c,
                                "recovery_attempt": recovery_attempt + 1,
                                "attempt_key": f"{c.get('attempt_key') or c.get('card_key')}:rescore-{recovery_attempt + 1}",
                                "routing_decision": rescored["routing_decision"],
                            }
                        )
                    else:
                        self.recoveries.append(
                            {"action": "sent_for_reauthoring", "family": chief, "card_key": c.get("card_key", ""),
                             "reason": "missing capability tier and no scored band; order re-authoring requested"}
                        )
                        self.vm_dispatches.append(
                            {"card_key": c.get("card_key", ""), "status": "sent_for_reauthoring",
                             "reason": "missing_capability_tier_unscorable"}
                        )
                elif not is_bad_input and not resolved_band:
                    self.recoveries.append(
                        {
                            "action": "refused_missing_band",
                            "family": chief,
                            "card_key": c.get("card_key", ""),
                            "reason": "missing scored capability_tier or routing_decision; refusing default band",
                            "family_idle": False,
                        }
                    )
                    self.vm_dispatches.append(
                        {
                            "card_key": c.get("card_key", ""),
                            "status": "refused",
                            "reason": "missing_recovery_band",
                        }
                    )
                else:
                    rec_payload = {
                        "card_key": c.get("card_key", ""),
                        "family": chief,
                        "role": c.get("role") or "implementer",
                        "input_sound": not is_bad_input,
                        "failure_reason": err_txt[:240],
                        "failed_rounds": max(2, recovery_attempt + 2),
                        "debt_ids": list(c.get("debt_ids") or []),
                    }
                    if resolved_band:
                        rec_payload["band"] = resolved_band
                    if c.get("capability_tier"):
                        rec_payload["capability_tier"] = c["capability_tier"]
                    if isinstance(c.get("routing_decision"), dict):
                        rec_payload["routing_decision"] = c["routing_decision"]
                    rec = await workflow.execute_child_workflow(
                        DE.FailureRecoveryWorkflow.run,
                        rec_payload,
                        id=f"recover-{c.get('card_key') or chief}-{recovery_attempt + 1}-{workflow.uuid4().hex[:6]}",
                    )
                    self.recoveries.append(rec)
                    if rec.get("action") == "escalated_tier" and isinstance(rec.get("routing"), dict):
                        routed = rec["routing"]
                        self.queue.append(
                            {
                                **c,
                                "recovery_attempt": recovery_attempt + 1,
                                "attempt_key": f"{c.get('attempt_key') or c.get('card_key')}:recover-{recovery_attempt + 1}",
                                "band": str(routed["band"]),
                                "capability_tier": str(routed["effort"]),
                                "routing_decision": routed,
                            }
                        )
            else:
                self.vm_dispatches.append({"card_key": c.get("card_key", ""), "status": "failed", "error": err_txt[:200]})
        finally:
            self.running -= 1
            if completed_ok or not use_recovery_v1 or routing_refused:
                self.done += 1

    @workflow.run
    async def run(self, a: dict) -> None:
        chief, wip = a["chief"], a.get("wip", 2)
        if a.get("vm_dispatch_cfg") is not None:
            self._vm_cfg = a["vm_dispatch_cfg"]
        # signals can arrive before run() starts: keep them, behind the carried-over queue
        self.queue = list(a.get("queue", [])) + self.queue
        # Existing runs have no marker here and keep replaying their legacy per-card patches
        # until they continue as new. Every newly started or continued run uses stable ids.
        self._stable_patches = (
            a.get("stable_patch_ids") is True or self._patched("chief-stable-patch-ids-v3")
        )
        if self._stable_patches:
            self._rollover_to_stable_patches = False
        workflow.upsert_search_attributes([CHIEF.value_set(chief), PROGRAM.value_set("chief-loop")])
        priority_queue_seq = 0
        while not workflow.info().is_continue_as_new_suggested() and not self._rollover_to_stable_patches:
            self._maybe_auto_rollover()
            if self._rollover_to_stable_patches:
                break
            budget_checked = self._legacy_patch_budget_reached()
            await workflow.wait_condition(
                lambda: self._rollover_to_stable_patches
                or (bool(self.queue) and self._active_running() < wip)
                or (not budget_checked and self._legacy_patch_budget_reached())
            )
            self._maybe_auto_rollover()
            if self._rollover_to_stable_patches:
                break
            if not self.queue:
                # The budget was crossed while the main loop was idle.
                continue
            priority_queue_now = False
            if any(_priority_order_name(q) for q in self.queue) or getattr(self, "_priority_waiting", []):
                priority_queue_seq += 1
                priority_queue_now = (
                    getattr(self, "_priority_queue_v2", False)
                    or self._patched("chief-stalled-priority-queue-v1")
                )
                if not priority_queue_now and self._patched(f"chief-stalled-priority-queue-v2-{priority_queue_seq}"):
                    self._priority_queue_v2 = True
                    priority_queue_now = True
            if priority_queue_now:
                self._priority_queue_enabled = True
                waiting_keys = {
                    str(q.get("card_key") or "").upper()
                    for q in getattr(self, "_priority_waiting", [])
                }
                self.queue = [q for q in self.queue if str(q.get("card_key") or "").upper() not in waiting_keys]
                self.queue.sort(key=lambda q: (0, _priority_order_name(q)) if _priority_order_name(q) else (1, ""))
                if not self.queue:
                    continue
            c = self.queue.pop(0)
            self.running += 1
            asyncio.ensure_future(self._run_card(c, chief))
        await workflow.wait_condition(lambda: self.running == 0)
        next_input = {"chief": chief, "wip": wip, "queue": self.queue}
        if self._rollover_to_stable_patches:
            next_input["stable_patch_ids"] = True
            if a.get("vm_dispatch_cfg") is not None:
                next_input["vm_dispatch_cfg"] = a["vm_dispatch_cfg"]
        workflow.continue_as_new(next_input)


@workflow.defn
class PrGateWorkflow:
    """One PR: snapshot -> CI + architect approvals -> TDD / Security / Policy child programs -> dry-run merge verdict."""
    @workflow.run
    async def run(self, a: dict) -> dict:
        chief, repo, pr, dry = a["chief"], a["repo"], a["pr"], True
        workflow.upsert_search_attributes([CHIEF.value_set(chief), CARD.value_set(a.get("card") or f"PR-{pr}")])
        snap = await act(A.pr_snapshot, chief, repo, pr, minutes=3)
        ci = await act(A.evaluate_ci, snap, chief, minutes=1)
        ap = await act(A.evaluate_approvals, snap, chief, minutes=1)
        g = {"chief": chief, "repo": repo, "snap": snap, "intention": a.get("intention", "den-mvp2")}
        wid = workflow.info().workflow_id
        tdd, sec, pol = await asyncio.gather(
            workflow.execute_child_workflow(TddGateProgram.run, g, id=f"{wid}-tdd"),
            workflow.execute_child_workflow(SecurityProgram.run, g, id=f"{wid}-sec"),
            workflow.execute_child_workflow(PolicyProgram.run, g, id=f"{wid}-pol"))
        m = tdd["metrics"]; cov = m.get("coverage_lines")
        verdicts = {"ci": ci["ok"], "approvals": ap["ok"], "tdd": tdd["ok"], "security": sec["ok"], "policy": pol["ok"],
                    "coverage>=85": cov is not None and cov >= 85.0}
        report_only = bool(a.get("report_only"))
        if report_only:   # READ-ONLY: record what the gates say, never produce a merge decision or any action
            bl = sorted(k for k, v in verdicts.items() if not v)
            md = {"action": "report_only", "blocking": bl}
        else:
            md = await act(A.merge_decision, chief, repo, snap, verdicts, dry, minutes=1)
        zs = sec["metrics"].get("zerosec", {})
        viol = lambda res: [v["code"] for v in res["violations"]]
        return {"pr": pr, "card": a.get("card"), "title": a.get("title", "")[:100], "head": snap["head"], "pr_state": snap.get("state"),
                "merge_state": snap.get("merge_state"), "gh_identity": snap.get("gh_identity"), "checks_source": snap.get("checks_source"),
                "decision": md["action"], "blocking": md["blocking"], "mode": "report_only" if report_only else "normal",
                "actions": [], **({"would_block": md["blocking"]} if report_only else {}),
                "gates": {"ci": ci["ok"], "approvals": ap["ok"], "tdd": tdd["ok"], "security": sec["ok"], "policy": pol["ok"],
                          "coverage>=85": verdicts["coverage>=85"]},
                "violations": {"ci": [c["name"] for c in ci["failing"]], "tdd": viol(tdd), "security": viol(sec), "policy": viol(pol)},
                "recorded": {"coverage_lines": cov, "kpi_status": m.get("kpi_status", "undefined"),
                             "inherited_missing": m.get("inherited_missing"),
                             "tests_base": m.get("tests_base"), "tests_head": m.get("tests_head"),
                             "foxguard_critical_new": zs.get("foxguard", {}).get("new_critical"),
                             "foxguard_high_new": zs.get("foxguard", {}).get("new_high"),
                             "sbom_new_high_critical": zs.get("sbom", {}).get("new_high_critical"),
                             "findings": findings_summary(sec["metrics"])}}


@workflow.defn
class SweepWorkflow:
    """Started by the den-sweep Schedule: mac_guard, list open PRs, gate each (child PrGateWorkflow), record a dry-run report.
    Never merges, never writes to GitHub."""
    @workflow.run
    async def run(self, a: dict) -> dict:
        chief = a.get("chief", "DEN")
        repo = a.get("repo", "COPUR/daily-ev-news-agent")
        g = await act(A.mac_guard, minutes=2)
        base = {"chief": chief, "repo": repo, "guard": g, "dry_run": True, "merged_on_github": False, "prs": []}
        workflow.upsert_search_attributes([CHIEF.value_set(chief), PROGRAM.value_set("sweep")])
        if not g.get("ok", False):
            return {**base, "state": "deferred"}
        lst = await act(A.list_open_prs, chief, repo, minutes=3)
        chosen = select_prs(lst["prs"], a.get("only"), a.get("cap", 10))
        ro = merge_report_only(lst.get("report_only"), a.get("report_only"))
        wid = workflow.info().workflow_id
        results = []
        for p in chosen:  # sequential: keeps Mac load and memory bounded
            try:
                r = await workflow.execute_child_workflow(
                    PrGateWorkflow.run, {"chief": chief, "repo": repo, "pr": p["number"], "card": p.get("card"), "title": p.get("title", ""),
                                         "intention": a.get("intention", "den-mvp2"),
                                         "report_only": is_report_only(p["number"], ro)},
                    id=f"{wid}-pr{p['number']}")
            except ChildWorkflowError as e:   # one unreadable PR must not hide the others
                cause = e
                while getattr(cause, "cause", None) is not None:
                    cause = cause.cause
                r = {"pr": p["number"], "card": p.get("card"), "decision": "error", "blocking": [], "actions": [],
                     "error": str(getattr(cause, "message", cause))[:300]}
            results.append(r)
        rep = {**base, "state": "done_dry_run", "gh_identity": lst["gh_identity"], "open_prs_seen": [p["number"] for p in lst["prs"]], "report_only_prs": ro,
               "prs": results}
        await act(A.record_sweep, rep, minutes=1)
        return rep
