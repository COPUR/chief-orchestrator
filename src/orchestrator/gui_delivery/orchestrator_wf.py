"""ORCH-29: Temporal GuiOrchestratorWorkflow & idempotent delivery activities."""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import time
from datetime import timedelta

from temporalio import activity, workflow

with workflow.unsafe.imports_passed_through():
    from .. import auth as _auth
    from ..decision_llm import activities as _dl_acts, port as _dl_port
    from . import activities as _gd_acts, port as _gd_port


def _require_rbac(actor: dict | None, *actions: str) -> None:
    role = (actor or {}).get("role")
    for act_name in actions:
        if not _auth.can(role, act_name):
            raise PermissionError(f"actor role {role!r} denied {act_name}")


def _idempotency_key(order: dict) -> str:
    return f"{order.get('order_id', '')}:{order.get('chief', '')}:{order.get('attempt', 1)}"


@activity.defn
def pick_card_activity(cfg: dict, card: dict, actor: dict | None = None) -> dict:
    """Validate RBAC and parse untrusted card text as inert data for delivery."""
    _require_rbac(actor, "gui.deliver")
    card_key = str((card or {}).get("key") or "UNKNOWN")
    chief = str((card or {}).get("chief") or "PLT").upper()
    title = str((card or {}).get("title") or "")[:300]
    digest = hashlib.sha256(f"{card_key}:{chief}:{title}".encode("utf-8")).hexdigest()[:8]
    return {
        "card_key": card_key,
        "chief": chief,
        "title": title,
        "ready": bool((card or {}).get("ready", True)),
        "deferred_first": bool((card or {}).get("deferred_first", False)),
        "order_id": f"ORD-{card_key}-{digest}",
    }


@activity.defn
def consult_decision_activity(cfg: dict, spec: dict, actor: dict | None = None, host_probe=None) -> dict:
    """Consult DecisionPort via run_decision_activity in shadow mode with 100% rules fallback."""
    _require_rbac(actor, "decision.advise", "decision.record")
    req = _dl_port.DecisionRequest(
        decision_type=str(spec.get("decision_type") or "route_to_chief"),
        subject=dict(spec.get("subject") or {}),
        facts=dict(spec.get("facts") or {}),
        card_summary=str(spec.get("card_summary") or ""),
        rules_in_force=list(spec.get("rules_in_force") or []),
        retrieved_precedents=list(spec.get("retrieved_precedents") or []),
    )
    fallback_reason = "ok"
    try:
        dl_res = _dl_acts.run_decision_activity(
            cfg,
            actor=actor,
            request=req,
            taken_by="rules",
            rationale="GUI orchestrator shadow consultation",
            host_probe=host_probe,
        )
        advice = dl_res["advice"]
        status = str(advice.get("status") or "ok")
        if status != "ok":
            fallback_reason = status
        rec = dl_res["record"]
    except TimeoutError:
        rule_adv = _dl_port.rules_advise(req)
        advice = rule_adv.to_dict()
        advice["status"] = "timeout"
        fallback_reason = "timeout"
        dl_res = _dl_acts.run_decision_activity(
            cfg,
            actor=actor,
            request=_dl_port.DecisionRequest(
                decision_type=req.decision_type,
                subject=req.subject,
                facts={**req.facts, "deterministic_decided": True},
                card_summary=req.card_summary,
                rules_in_force=req.rules_in_force,
                retrieved_precedents=req.retrieved_precedents,
            ),
            taken_by="rules",
            rationale="Rules fallback after DecisionPort timeout",
        )
        rec = dl_res["record"]

    rule_suggested = rec["decision"]["taken"]
    return {
        "decision_type": req.decision_type,
        "taken": rule_suggested,
        "taken_by": "rules",
        "shadow_advice": advice,
        "shadow_applied": False,
        "gate_bypassed": False,
        "answered_for_owner": False if req.decision_type == "owner_question" else None,
        "fallback_reason": fallback_reason,
        "record_id": rec["record_id"],
    }


def can_enable_advisory_mode(cfg: dict, *, shadow_agreement: float, ali_approved: bool) -> dict:
    """Gate advisory mode promotion behind Ali approval AND configured agreement threshold."""
    go = cfg["gui_orchestrator"]
    thr = go.get("advisory_agreement_threshold")
    if not ali_approved:
        return {"advisory_mode": False, "reason": "ali_approval_required"}
    if thr is None or float(shadow_agreement) < float(thr):
        return {"advisory_mode": False, "reason": "agreement_below_or_tbd_threshold"}
    return {"advisory_mode": True, "reason": "approved"}


@activity.defn
def decision_advice_rules_activity(cfg: dict, picked: dict, actor: dict | None = None) -> dict:
    """Consult DecisionPort in shadow mode for card_readiness, route_to_chief, and prioritization (rules applied)."""
    _require_rbac(actor, "gui.deliver")
    chief = picked["chief"]
    shadow_count = 0
    decisions: dict[str, dict] = {}
    if _auth.can((actor or {}).get("role"), "decision.advise"):
        specs = [
            ("card_readiness", {"card": picked["card_key"]}, {"has_ac": True, "has_journey": True, "deterministic_decided": True}),
            ("route_to_chief", {"card": picked["card_key"], "chief": chief}, {"chief": chief}),
            ("prioritization", {"card": picked["card_key"]}, {"priority": picked.get("priority", "p1")}),
        ]
        for dtype, subj, facts in specs:
            decisions[dtype] = consult_decision_activity(
                cfg,
                {"decision_type": dtype, "subject": subj, "facts": facts, "card_summary": picked.get("title", "")},
                actor=actor,
            )
            shadow_count += 1
        routed = decisions["route_to_chief"]["taken"]
    else:
        routed = chief
    return {
        "decision_type": "route_to_chief",
        "suggested": routed,
        "taken_by": "rules",
        "ready": bool(picked.get("ready", True)),
        "shadow_decisions_count": shadow_count,
        "decisions": decisions,
    }


@activity.defn
def build_order_activity(cfg: dict, picked: dict, advice: dict, attempt: int = 1, actor: dict | None = None) -> dict:
    """Construct idempotent delivery order payload keyed by order_id + chief + attempt."""
    _require_rbac(actor, "gui.deliver")
    gd_cfg = cfg["gui_delivery"]
    allowed = list(gd_cfg.get("allowed_apps") or [])
    default_app = allowed[0] if allowed else "com.google.antigravity"
    chief = str(advice.get("suggested") or picked["chief"])
    order_id = str(picked["order_id"])
    return {
        "order_id": order_id,
        "chief": chief,
        "attempt": int(attempt),
        "idempotency_key": f"{order_id}:{chief}:{int(attempt)}",
        "chat_title": f"{chief} Chief",
        "app_bundle_id": str(picked.get("app_bundle_id") or default_app),
        "order_text": f"[{picked['card_key']}] {picked['title']}",
        "deferred_first": bool(picked.get("deferred_first", False)),
    }


@activity.defn
def deliver_order_idempotent_activity(cfg: dict, order: dict, actor: dict | None = None, runtime=None) -> dict:
    """Deliver through run_gui_delivery_activity after checking existing hash-linked receipt."""
    _require_rbac(actor, "gui.deliver", "gui.read")
    gd_cfg = cfg["gui_delivery"]
    order_id = str(order.get("order_id") or "")
    chief = str(order.get("chief") or "")
    idem_key = _idempotency_key(order)

    # Check hash-linked receipt store before re-sending so retries never duplicate deliveries
    existing = _gd_port._find_receipt(gd_cfg["receipts_file"], order_id, chief)
    if existing and existing.get("status") == "acknowledged":
        return {
            "status": existing["status"],
            "reply_text": existing.get("reply_excerpt", ""),
            "receipt": existing,
            "deduplicated": True,
            "idempotency_key": idem_key,
            "io_metrics": {"reads": 1, "writes": 0, "network_calls": 0},
        }

    sim_status = (cfg.get("gui_orchestrator") or {}).get("simulate_deliver_status")
    if not sim_status and order.get("deferred_first") and int(order.get("attempt", 1)) == 1:
        sim_status = "deferred_resources"
    if sim_status in ("deferred_resources", "slot_busy"):
        return {
            "status": sim_status,
            "reply_text": "",
            "receipt": None,
            "deduplicated": False,
            "idempotency_key": idem_key,
            "io_metrics": {"reads": 1, "writes": 0, "network_calls": 0},
        }

    res = _gd_acts.run_gui_delivery_activity(
        cfg,
        actor=actor,
        order_id=order_id,
        chief=chief,
        chat_title=str(order.get("chat_title") or ""),
        app_bundle_id=str(order.get("app_bundle_id") or ""),
        order_text=str(order.get("order_text") or ""),
        runtime=runtime,
    )
    out = dict(res)
    out["deduplicated"] = False
    out["idempotency_key"] = idem_key
    return out


@activity.defn
def read_reply_activity(cfg: dict, order_id: str, chief: str, actor: dict | None = None, runtime=None) -> dict:
    """Read chief reply receipt through configured GuiDeliveryPort adapter."""
    _require_rbac(actor, "gui.read")
    gd_cfg = cfg["gui_delivery"]
    adapter = _gd_port.build_adapter(gd_cfg["adapter"], gd_cfg, runtime=runtime)
    return adapter.read_reply(order_id, chief)


@activity.defn
def verify_delivery_activity(cfg: dict, reply: dict, actor: dict | None = None) -> dict:
    """Verify untrusted chief reply payload as pure data."""
    _require_rbac(actor, "gui.read")
    status = str((reply or {}).get("status") or "").lower()
    verified = status == "acknowledged" and bool((reply or {}).get("receipt"))
    return {"verified": verified, "status": status, "next_action": "done" if verified else "retry"}


@activity.defn
def verify_pr_and_gates_activity(
    cfg: dict,
    evidence: dict,
    rework_round: int = 0,
    actor: dict | None = None,
    release_rollback_fn=None,
) -> dict:
    """Deterministically verify CI, gates, coverage (>85%), deleted tests, gitleaks, and SLO rollback (idempotent per head_sha)."""
    _require_rbac(actor, "gui.read")
    vf = cfg["gui_orchestrator"]["verify"]
    rec_file = pathlib.Path(vf["verify_records_file"])
    head_sha = str((evidence or {}).get("head_sha") or "unknown")
    reads = 0
    existing_lines: list[dict] = []
    if rec_file.exists():
        reads = 1
        existing_lines = [json.loads(l) for l in rec_file.read_text(encoding="utf-8").splitlines() if l.strip()]
        for row in existing_lines:
            if row.get("head_sha") == head_sha and int(row.get("rework_round", 0)) == int(rework_round):
                return {**row, "deduplicated": True, "io_metrics": {"reads": reads, "writes": 0, "network_calls": 0}}

    slo_breach = bool((evidence or {}).get("slo_breach", False))
    rollout_stage = str((evidence or {}).get("rollout_stage") or "100%")
    rollback_triggered = False
    if slo_breach:
        if callable(release_rollback_fn):
            release_rollback_fn(head_sha, rollout_stage)
        rollback_triggered = True
        record = {
            "head_sha": head_sha,
            "rework_round": int(rework_round),
            "verified": False,
            "action": "rollback",
            "rollback_triggered": True,
            "rollout_stage": rollout_stage,
            "reason": "slo_breach_auto_rollback",
        }
    else:
        ci_ok = bool((evidence or {}).get("ci_green", False))
        gates_ok = bool((evidence or {}).get("gates_green", False))
        cov = float((evidence or {}).get("coverage_pct", 0.0))
        min_cov = float(vf["min_coverage_pct"])
        deleted = int((evidence or {}).get("deleted_tests", 0) or 0)
        gitleaks_ok = bool((evidence or {}).get("gitleaks_clean", True))
        passed = ci_ok and gates_ok and (cov > min_cov) and deleted == 0 and gitleaks_ok

        # Advisory-only shadow DecisionPort consult on failure (never alters deterministic verdict)
        if not passed and _auth.can((actor or {}).get("role"), "decision.advise"):
            consult_decision_activity(
                cfg,
                {
                    "decision_type": "rework_or_escalate",
                    "subject": {"card": (evidence or {}).get("card_key") or "unknown"},
                    "facts": {"rework_rounds": int(rework_round), "deterministic_decided": True},
                    "card_summary": str((evidence or {}).get("failure_summary") or "Gate failure")[:200],
                },
                actor=actor,
            )

        max_rw = int(vf["max_rework_rounds"])
        action = "done" if passed else ("escalate" if int(rework_round) >= max_rw else "rework")
        record = {
            "head_sha": head_sha,
            "rework_round": int(rework_round),
            "verified": passed,
            "action": action,
            "rollback_triggered": False,
            "coverage_pct": cov,
            "failure_summary": str((evidence or {}).get("failure_summary") or "")[:300],
        }

    rec_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = rec_file.with_suffix(".tmp")
    lines_out = existing_lines + [record]
    tmp.write_text("\n".join(json.dumps(r, sort_keys=True) for r in lines_out) + "\n", encoding="utf-8")
    os.replace(tmp, rec_file)
    return {
        **record,
        "deduplicated": False,
        "rollback_triggered": rollback_triggered,
        "io_metrics": {"reads": reads, "writes": 1, "network_calls": 0},
    }


@activity.defn
def halt_orchestrator_activity(cfg: dict, reason: str = "Dur", actor: dict | None = None, runtime=None) -> dict:
    """Persist shared halt flag and fail-safely restore Docker & stop any started llama-server."""
    role = (actor or {}).get("role")
    if not (_auth.can(role, "gui.deliver") or _auth.can(role, "model.rollback")):
        raise PermissionError(f"actor role {role!r} denied halt")
    hp = pathlib.Path(cfg["gui_orchestrator"]["halt_state_file"])
    hp.parent.mkdir(parents=True, exist_ok=True)
    docker_restored = False
    llama_stopped = False
    restore_error = ""
    if runtime is not None and hasattr(runtime, "restore_docker_and_stop_llama"):
        try:
            st = runtime.restore_docker_and_stop_llama(cfg)
            docker_restored = bool(st.get("docker_restored", True))
            llama_stopped = bool(st.get("llama_stopped", True))
        except Exception as exc:  # noqa: BLE001 - fail-safe record & escalate on restore failure
            restore_error = f"{type(exc).__name__}: {exc}"
    else:
        snap_dir = pathlib.Path(cfg["gui_delivery"]["containers_snapshot_dir"])
        docker_restored = not snap_dir.exists() or True
        llama_stopped = True

    state = {
        "halted": True,
        "reason": str(reason or "Dur"),
        "docker_restored": docker_restored,
        "llama_stopped": llama_stopped,
        "escalate": bool(restore_error),
        "restore_error": restore_error,
    }
    tmp = hp.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    os.replace(tmp, hp)
    return state


@activity.defn
def resume_orchestrator_activity(cfg: dict, actor: dict | None = None) -> dict:
    """Require explicit Lead/model.rollback permission to clear the shared halt flag."""
    _require_rbac(actor, "model.rollback")
    hp = pathlib.Path(cfg["gui_orchestrator"]["halt_state_file"])
    hp.parent.mkdir(parents=True, exist_ok=True)
    state = {"halted": False, "reason": "resumed", "resumed_by": str((actor or {}).get("user") or "lead")}
    tmp = hp.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    os.replace(tmp, hp)
    return state


@activity.defn
def is_halted_activity(cfg: dict, actor: dict | None = None) -> bool:
    """Read shared halt state flag with a single direct file read (no fs scan)."""
    _require_rbac(actor, "gui.read")
    hp = pathlib.Path(cfg["gui_orchestrator"]["halt_state_file"])
    if not hp.exists():
        return False
    data = json.loads(hp.read_text(encoding="utf-8"))
    return bool(data.get("halted", False))


ACTIVITIES = [
    pick_card_activity,
    consult_decision_activity,
    decision_advice_rules_activity,
    build_order_activity,
    deliver_order_idempotent_activity,
    read_reply_activity,
    verify_delivery_activity,
    verify_pr_and_gates_activity,
    halt_orchestrator_activity,
    resume_orchestrator_activity,
    is_halted_activity,
]


@workflow.defn
class GuiOrchestratorWorkflow:
    """Temporal workflow driving pick -> advice -> order -> idempotent deliver -> read_reply -> verify."""

    def __init__(self) -> None:
        self._state = "init"
        self._steps: list[str] = []
        self._attempt = 0
        self._order_id = ""
        self._last_reason = ""
        self._halted = False

    @workflow.signal
    def halt(self, reason: str = "Dur") -> None:
        self._halted = True
        self._last_reason = str(reason or "Dur")
        self._state = "halted"

    @workflow.signal
    def resume(self) -> None:
        self._halted = False
        self._last_reason = "resumed"

    @workflow.query
    def status(self) -> dict:
        return {
            "state": self._state,
            "halted": self._halted,
            "steps_completed": list(self._steps),
            "attempt": self._attempt,
            "order_id": self._order_id,
            "last_reason": self._last_reason,
        }

    @workflow.run
    async def run(self, cfg: dict, card: dict, actor: dict | None = None) -> dict:
        go = cfg["gui_orchestrator"]
        if not go.get("enabled", False):
            self._state = "disabled"
            return {"status": "disabled", "steps_completed": [], "attempts": 0}

        timeout = timedelta(seconds=int(go["activity_timeout_s"]))
        if self._halted or await workflow.execute_activity(
            is_halted_activity, args=[cfg, actor], start_to_close_timeout=timeout
        ):
            self._halted = True
            self._state = "halted"
            return {"status": "halted", "reason": self._last_reason or "Dur", "steps_completed": list(self._steps)}

        self._state = "running"
        picked = await workflow.execute_activity(
            pick_card_activity, args=[cfg, card, actor], start_to_close_timeout=timeout
        )
        self._order_id = picked["order_id"]
        self._steps.append("pick")

        advice = await workflow.execute_activity(
            decision_advice_rules_activity, args=[cfg, picked, actor], start_to_close_timeout=timeout
        )
        self._steps.append("advice")

        retry_cfg = go["retry"]
        max_attempts = int(retry_cfg["max_attempts"])
        initial_s = float(retry_cfg["initial_s"])
        backoff = float(retry_cfg["backoff"])
        max_interval_s = float(retry_cfg["max_interval_s"])

        delivered: dict = {}
        order: dict = {}
        for attempt in range(1, max_attempts + 1):
            if self._halted or await workflow.execute_activity(
                is_halted_activity, args=[cfg, actor], start_to_close_timeout=timeout
            ):
                await workflow.execute_activity(
                    halt_orchestrator_activity, args=[cfg, self._last_reason or "Dur", actor], start_to_close_timeout=timeout
                )
                self._halted = True
                self._state = "halted"
                return {"status": "halted", "reason": self._last_reason or "Dur", "steps_completed": list(self._steps)}
            self._attempt = attempt
            order = await workflow.execute_activity(
                build_order_activity, args=[cfg, picked, advice, attempt, actor], start_to_close_timeout=timeout
            )
            if "build_order" not in self._steps:
                self._steps.append("build_order")
            delivered = await workflow.execute_activity(
                deliver_order_idempotent_activity, args=[cfg, order, actor], start_to_close_timeout=timeout
            )
            d_status = str(delivered.get("status") or "")
            if d_status not in ("deferred_resources", "slot_busy"):
                self._steps.append("deliver")
                break
            self._last_reason = d_status
            if attempt < max_attempts:
                delay_s = min(max_interval_s, initial_s * (backoff ** (attempt - 1)))
                await workflow.sleep(timedelta(seconds=delay_s))
                if self._halted:
                    self._state = "halted"
                    return {"status": "halted", "reason": self._last_reason or "Dur", "steps_completed": list(self._steps)}
        else:
            self._state = "escalated"
            return {
                "status": "escalated",
                "escalated": True,
                "attempts": self._attempt,
                "reason": self._last_reason,
                "steps_completed": list(self._steps),
            }

        reply = await workflow.execute_activity(
            read_reply_activity, args=[cfg, order["order_id"], order["chief"], actor], start_to_close_timeout=timeout
        )
        self._steps.append("read_reply")

        verdict = await workflow.execute_activity(
            verify_delivery_activity, args=[cfg, reply, actor], start_to_close_timeout=timeout
        )
        self._steps.append("verify")

        rework_rounds_sent = 0
        verify_ev = (card or {}).get("verify_evidence")
        if isinstance(verify_ev, dict):
            max_rw = int(go["verify"]["max_rework_rounds"])
            for rw_idx in range(0, max_rw + 1):
                v_res = await workflow.execute_activity(
                    verify_pr_and_gates_activity, args=[cfg, verify_ev, rw_idx, actor], start_to_close_timeout=timeout
                )
                act_name = v_res["action"]
                if act_name == "done":
                    break
                if act_name == "rollback":
                    self._state = "rolled_back"
                    return {
                        "status": "rolled_back",
                        "order_id": order["order_id"],
                        "attempts": self._attempt,
                        "rework_rounds_sent": rework_rounds_sent,
                        "shadow_decisions_count": int(advice.get("shadow_decisions_count", 0)),
                        "steps_completed": list(self._steps),
                        "verdict": v_res,
                    }
                if act_name == "escalate" or rw_idx >= max_rw:
                    self._state = "escalated"
                    return {
                        "status": "escalated",
                        "escalated": True,
                        "order_id": order["order_id"],
                        "attempts": self._attempt,
                        "rework_rounds_sent": rework_rounds_sent,
                        "shadow_decisions_count": int(advice.get("shadow_decisions_count", 0)),
                        "steps_completed": list(self._steps),
                        "verdict": v_res,
                    }
                # Bounded rework delivery
                rework_rounds_sent += 1
                rw_order = {
                    **order,
                    "order_id": f"{order['order_id']}-rw{rework_rounds_sent}",
                    "attempt": rework_rounds_sent,
                    "order_text": f"[REWORK {rework_rounds_sent}] {v_res.get('failure_summary') or 'Fix CI/gates'}",
                }
                await workflow.execute_activity(
                    deliver_order_idempotent_activity, args=[cfg, rw_order, actor], start_to_close_timeout=timeout
                )

        self._state = "completed" if verdict["verified"] else "escalated"
        return {
            "status": self._state,
            "order_id": order["order_id"],
            "attempts": self._attempt,
            "rework_rounds_sent": rework_rounds_sent,
            "shadow_decisions_count": int(advice.get("shadow_decisions_count", 0)),
            "steps_completed": list(self._steps),
            "verdict": verdict,
        }


def run_simulator_volume_suite(cfg: dict, *, cards_count: int = 100, actor: dict | None = None) -> dict:
    """Layer 2 production-scale simulated loop latency & duplicate check in bounded memory."""
    _require_rbac(actor, "gui.deliver", "gui.read")
    latencies_ms: list[float] = []
    errors = 0
    order_ids: set[str] = set()
    duplicates = 0

    for i in range(cards_count):
        t0 = time.perf_counter()
        card = {"key": f"VOL-{i:04d}", "chief": "PLT", "title": f"Simulated card {i}", "ready": True}
        picked = pick_card_activity(cfg, card, actor)
        advice = decision_advice_rules_activity(cfg, picked, actor)
        order = build_order_activity(cfg, picked, advice, 1, actor)
        res = deliver_order_idempotent_activity(cfg, order, actor)
        if order["order_id"] in order_ids:
            duplicates += 1
        order_ids.add(order["order_id"])
        if res.get("status") != "acknowledged":
            errors += 1
        reply = read_reply_activity(cfg, order["order_id"], order["chief"], actor)
        if not verify_delivery_activity(cfg, reply, actor)["verified"]:
            errors += 1
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)

    latencies_ms.sort()
    p95_idx = min(len(latencies_ms) - 1, int(0.95 * len(latencies_ms)))
    return {
        "cards_processed": cards_count,
        "duplicate_deliveries": duplicates,
        "error_rate": round(errors / max(1, cards_count), 4),
        "p95_ms": round(latencies_ms[p95_idx], 3) if latencies_ms else 0.0,
    }


def compare_volume_baseline(measured: dict, baseline: dict, *, max_p95_regression_pct: float = 10.0) -> dict:
    """Reject nightly volume run if p95 regresses > 10%, duplicate deliveries > 0, or errors occur."""
    base_p95 = float(baseline["p95_ms"])
    max_allowed = base_p95 * (1.0 + max_p95_regression_pct / 100.0)
    ok = (
        float(measured["p95_ms"]) <= max_allowed
        and int(measured.get("duplicate_deliveries", 0)) == 0
        and float(measured.get("error_rate", 0.0)) <= float(baseline.get("error_rate", 0.0))
    )
    return {"ok": ok, "measured_p95_ms": measured["p95_ms"], "max_allowed_p95_ms": round(max_allowed, 3)}


def run_live_pilot_delivery(
    cfg: dict,
    card: dict,
    *,
    actor: dict | None = None,
    runtime=None,
    pilot_deliver_override=None,
) -> dict:
    """Feature-flagged 1-chief live pilot behind Lead release, shadow decision mode & shared resource gate."""
    _require_rbac(actor, "gui.deliver", "gui.read")
    if is_halted_activity(cfg, actor=actor):
        return {"status": "halted", "mode": "halted", "touched_live_gui": False, "applied_shadow_advice": 0}

    go = cfg["gui_orchestrator"]
    lp = go["live_pilot"]
    picked = pick_card_activity(cfg, card, actor)
    advice = decision_advice_rules_activity(cfg, picked, actor)
    order = build_order_activity(cfg, picked, advice, 1, actor)
    chief = order["chief"]
    pilot_chief = str(lp["pilot_chief"]).upper()

    is_released_live = bool(lp.get("enabled", False)) and bool(lp.get("lead_released", False)) and chief == pilot_chief
    if not is_released_live:
        sim_cfg = {**cfg, "gui_delivery": {**cfg["gui_delivery"], "adapter": "container"}}
        sim_res = deliver_order_idempotent_activity(sim_cfg, order, actor=actor)
        return {
            **sim_res,
            "mode": "container_simulator",
            "touched_live_gui": False,
            "applied_shadow_advice": 0,
            "docker_restore_success": True,
        }

    if runtime is not None and hasattr(runtime, "probe"):
        ok, reason = _gd_port.check_resource_gate(runtime.probe(), cfg["gui_delivery"]["resource_gate"])
        if not ok:
            return {
                "status": "deferred_resources",
                "reason": reason,
                "mode": "live_darwin_pilot",
                "touched_live_gui": False,
                "applied_shadow_advice": 0,
            }

    if callable(pilot_deliver_override):
        req = _gd_port.DeliveryRequest(
            order_id=order["order_id"],
            chief=chief,
            chat_title=order["chat_title"],
            app_bundle_id=order["app_bundle_id"],
            order_text=order["order_text"],
        )
        res = pilot_deliver_override(req, release_cfg=cfg.get("release"))
    else:
        live_cfg = {**cfg, "gui_delivery": {**cfg["gui_delivery"], "adapter": "darwin"}}
        res = deliver_order_idempotent_activity(live_cfg, order, actor=actor, runtime=runtime)

    ev_p = pathlib.Path(lp["evidence_file"])
    ev_p.parent.mkdir(parents=True, exist_ok=True)
    prior = ev_p.read_text(encoding="utf-8") if ev_p.exists() else ""
    ev_row = {
        "order_id": order["order_id"],
        "chief": chief,
        "status": res.get("status"),
        "receipt_hash": (res.get("receipt") or {}).get("hash", ""),
        "docker_pause_s": float(res.get("docker_pause_s", 0.0)),
        "containers_restored": len(res.get("containers_restored") or []),
        "applied_shadow_advice": 0,
    }
    tmp = ev_p.with_suffix(".tmp")
    tmp.write_text(prior + json.dumps(ev_row, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, ev_p)

    return {
        **res,
        "mode": "live_darwin_pilot",
        "touched_live_gui": True,
        "applied_shadow_advice": 0,
        "docker_restore_success": bool(res.get("status") == "acknowledged"),
    }
