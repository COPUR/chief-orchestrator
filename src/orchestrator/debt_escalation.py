"""Temporal-native non-blocking gates, DEBT carry-forward store, and failure recovery (PLT-275).

Trace: UC-PLT-145 / PLT-FS-96 / PLT-F195.
Zero new dependencies; no external bot/EL in loop; Temporal-native child workflows, retries,
start-to-close timeouts, and activity heartbeats.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import pathlib
from typing import Any, Callable, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from . import model_routing as _mr
    from .mask import mask as _mask

RECOVERY_RETRY_POLICY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=30),
    non_retryable_error_types=["ValueError"],
)

_SECURITY_BLOCKER_CODES = frozenset({"secrets_detected", "critical_cve", "secret_leak", "cve_critical"})
_DEBT_HOOKS: dict[str, Any] = {}


def set_debt_runtime_hooks(**hooks: Any) -> dict[str, Any]:
    for k, v in hooks.items():
        if v is not None:
            _DEBT_HOOKS[k] = v
    return dict(_DEBT_HOOKS)


def clear_debt_runtime_hooks() -> None:
    _DEBT_HOOKS.clear()


def _safe_heartbeat(detail: str) -> None:
    try:
        activity.heartbeat(detail)
    except RuntimeError:
        pass


class DebtLedgerStore:
    """Append-only Postgres/Kaneo-compatible DEBT ledger store keyed by debt_id."""

    def __init__(self, path: str | pathlib.Path) -> None:
        self.path = pathlib.Path(path)

    def _read_events(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        out: list[dict[str, Any]] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        out.append(obj)
                except json.JSONDecodeError:
                    continue
        return out

    def _append_event(self, rec: Mapping[str, Any]) -> dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        safe = dict(rec)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(_mask(json.dumps(safe, sort_keys=True)) + "\n")
        return safe

    def record_debt(
        self,
        *,
        family: str,
        repo: str,
        card_key: str,
        gate: str,
        finding: str,
        severity: str,
        src_ref: str,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        digest = hashlib.sha256(f"{family}|{repo}|{card_key}|{gate}|{finding}|{src_ref}".encode("utf-8")).hexdigest()[:8].upper()
        debt_id = f"DEBT-{str(family).strip().upper()}-{digest}"
        rec = {
            "event": "debt_opened",
            "debt_id": debt_id,
            "family": str(family).strip().upper(),
            "repo": str(repo).strip(),
            "card_key": str(card_key).strip().upper(),
            "gate": str(gate).strip().lower(),
            "finding": _mask(str(finding).strip()),
            "severity": str(severity).strip().lower(),
            "src_ref": str(src_ref).strip(),
            "status": "open",
            "created_at": now,
        }
        return self._append_event(rec)

    def mark_cleared(self, debt_id: str, *, pr_ref: str) -> dict[str, Any]:
        rec = {
            "event": "debt_cleared",
            "debt_id": str(debt_id).strip(),
            "status": "cleared",
            "cleared_by_pr": str(pr_ref).strip(),
            "cleared_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        return self._append_event(rec)

    def open_debt_for(self, *, family: str, repo: str | None = None) -> list[dict[str, Any]]:
        fam_u = str(family).strip().upper()
        repo_s = str(repo or "").strip()
        state: dict[str, dict[str, Any]] = {}
        for ev in self._read_events():
            did = str(ev.get("debt_id") or "")
            if not did:
                continue
            if ev.get("event") == "debt_opened":
                state[did] = dict(ev)
            elif ev.get("event") == "debt_cleared" and did in state:
                state[did]["status"] = "cleared"
        return [
            rec
            for rec in state.values()
            if rec.get("status") == "open"
            and rec.get("family") == fam_u
            and (not repo_s or rec.get("repo") == repo_s)
        ]


def format_debt_to_clear_section(open_debts: list[Mapping[str, Any]], *, max_chars: int = 1500) -> str:
    """Format open debt records as a bounded <= 1500-char 'Debt to clear' block listing every debt ID."""
    if not open_debts:
        return ""
    ids = [str(d.get("debt_id") or "").strip() for d in open_debts if d.get("debt_id")]
    header = f"Debt to clear: {', '.join(ids)}"
    lines = [header]
    budget = max(len(header), int(max_chars))
    for d in open_debts:
        did = str(d.get("debt_id") or "").strip()
        sev = str(d.get("severity") or "minor")
        gate = str(d.get("gate") or "gate_b")
        finding = _mask(str(d.get("finding") or "").strip())[:160]
        cand = f"- {did} [{gate}/{sev}] ({d.get('src_ref', '')}): {finding}"
        joined = "\n".join(lines + [cand])
        if len(joined) <= budget:
            lines.append(cand)
        else:
            break
    out = "\n".join(lines)
    return out[:budget]


def attach_debt_to_order(order_text: str, open_debts: list[Mapping[str, Any]], *, max_chars: int = 1500) -> str:
    """Append 'Debt to clear' section (<=1500 chars) to the next family/repo order when open debt exists."""
    section = format_debt_to_clear_section(open_debts, max_chars=max_chars)
    if not section:
        return order_text
    base = str(order_text or "").rstrip("\n")
    return f"{base}\n\n{section}\n"


def verify_and_clear_debt(
    *,
    store: DebtLedgerStore,
    family: str,
    repo: str,
    cleared_ids: list[str],
    pr_ref: str,
) -> dict[str, Any]:
    """Gate B verification of cleared debt IDs against open debt for family/repo."""
    open_items = store.open_debt_for(family=family, repo=repo)
    open_ids = [str(d["debt_id"]) for d in open_items]
    cleared_set = {str(x).strip() for x in (cleared_ids or []) if str(x).strip()}
    actually_cleared: list[str] = []
    remaining: list[str] = []
    for oid in open_ids:
        if oid in cleared_set:
            store.mark_cleared(oid, pr_ref=pr_ref)
            actually_cleared.append(oid)
        else:
            remaining.append(oid)
    return {
        "all_cleared": len(remaining) == 0,
        "cleared_ids": actually_cleared,
        "remaining_ids": remaining,
    }


def _is_security_blocker(finding: Mapping[str, Any]) -> bool:
    sev = str(finding.get("severity") or "").strip().upper()
    code = str(finding.get("code") or "").strip().lower()
    return (bool(finding.get("security")) and sev == "BLOCKER") or (code in _SECURITY_BLOCKER_CODES)


def evaluate_nonblocking_gate_b_decision(
    *,
    family: str,
    repo: str,
    card_key: str,
    pr_ref: str,
    findings: list[Mapping[str, Any]],
    debt_store: DebtLedgerStore,
    p0_router: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Non-blocking Gate B: Security BLOCKER refuses main merge + routes P0 fix; other findings record DEBT without idling family."""
    sec_blockers = [f for f in (findings or []) if _is_security_blocker(f)]
    non_sec = [f for f in (findings or []) if not _is_security_blocker(f)]

    debt_recorded: list[dict[str, Any]] = []
    for f in non_sec:
        debt_recorded.append(
            debt_store.record_debt(
                family=family,
                repo=repo,
                card_key=card_key,
                gate="gate_b",
                finding=str(f.get("message") or f.get("code") or "gate_b_finding"),
                severity=str(f.get("severity") or "minor"),
                src_ref=pr_ref,
            )
        )

    p0_routed = False
    if sec_blockers:
        if p0_router is not None:
            p0_router(
                {
                    "priority": "P0",
                    "family": str(family).strip().upper(),
                    "repo": repo,
                    "card_key": card_key,
                    "pr_ref": pr_ref,
                    "security_blockers": [dict(x) for x in sec_blockers],
                }
            )
            p0_routed = True
        return {
            "allow_main_merge": False,
            "family_blocked": False,
            "p0_routed": p0_routed,
            "security_blockers": [dict(x) for x in sec_blockers],
            "debt_recorded": debt_recorded,
        }

    return {
        "allow_main_merge": True,
        "family_blocked": False,
        "p0_routed": False,
        "security_blockers": [],
        "debt_recorded": debt_recorded,
    }


@activity.defn(name="escalate_tier_activity")
def escalate_tier_activity(payload: dict[str, Any]) -> dict[str, Any]:
    _safe_heartbeat("escalate_tier_start")
    routed = _mr.compute_routing_decision(
        card_key=str(payload.get("card_key") or ""),
        family=str(payload.get("family") or "PLT"),
        role=str(payload.get("role") or "implementer"),
        band=str(payload.get("band") or "S2"),
        risk_flags=list(payload.get("risk_flags") or []),
        failed_rounds=max(2, int(payload.get("failed_rounds") or 2)),
        input_spec_sound=True,
        debt_ids=list(payload.get("debt_ids") or []),
    )
    _safe_heartbeat("escalate_tier_done")
    return routed


@activity.defn(name="redraft_bad_input_activity")
def redraft_bad_input_activity(payload: dict[str, Any]) -> dict[str, Any]:
    _safe_heartbeat("redraft_start")
    redrafter = _DEBT_HOOKS.get("ba_redrafter")
    if redrafter is not None:
        out = dict(redrafter(payload))
    else:
        from . import chief_feed as _cf
        out = _cf.ba_mvp_iteration_generate({"family": str(payload.get("family") or "PLT")})
    _safe_heartbeat("redraft_done")
    return out


@workflow.defn(name="DebtEscalationChildWorkflow")
class DebtEscalationChildWorkflow:
    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            "escalate_tier_activity",
            payload,
            start_to_close_timeout=timedelta(seconds=60),
            heartbeat_timeout=timedelta(seconds=20),
            retry_policy=RECOVERY_RETRY_POLICY,
        )


@workflow.defn(name="FailureRecoveryWorkflow")
class FailureRecoveryWorkflow:
    """Temporal-native failure/timeout recovery: sound -> escalate child WF; bad/unmapped -> BA redraft; never idle."""

    @workflow.run
    async def run(self, cfg: dict[str, Any]) -> dict[str, Any]:
        if bool(cfg.get("input_sound", True)):
            routed = await workflow.execute_child_workflow(
                DebtEscalationChildWorkflow.run,
                cfg,
                id=f"{workflow.info().workflow_id}/child/escalate",
            )
            return {
                "action": "escalated_tier",
                "family": str(cfg.get("family") or "PLT"),
                "card_key": str(cfg.get("card_key") or ""),
                "routing": routed,
                "family_idle": False,
            }

        redrafted = await workflow.execute_activity(
            "redraft_bad_input_activity",
            cfg,
            start_to_close_timeout=timedelta(seconds=90),
            heartbeat_timeout=timedelta(seconds=30),
            retry_policy=RECOVERY_RETRY_POLICY,
        )
        return {
            "action": "ba_redraft",
            "family": str(cfg.get("family") or "PLT"),
            "card_key": str(cfg.get("card_key") or ""),
            "redraft": redrafted,
            "family_idle": False,
        }
