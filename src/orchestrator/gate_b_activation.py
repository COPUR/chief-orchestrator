"""Gate B activation wiring: Temporal schedule, PR check event handler, dry-run baseline gate, and Kaneo switch record.

Trace: UC-PLT-GATE-B-ACTIVATION / FS-PLT-GATE-B-AUTOMERGE / F-PLT-GATE-B-SCHEDULE-ACTIVATION (PLT-197).
Namespace: agentops | Schedule: gate-b-automerge-sweep (30-min cadence).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import os
import re
from typing import Any, Callable, Iterable, Mapping

from . import gate_b
from .gate_b import evaluate_and_execute_gate_b

SCHEDULE_ID = "gate-b-automerge-sweep"
TEMPORAL_NAMESPACE = "agentops"
SWEEP_INTERVAL = timedelta(minutes=30)
SWEEP_INTERVAL_SECONDS = int(SWEEP_INTERVAL.total_seconds())
REQUIRED_DRY_RUN_BASELINE_PRS: tuple[str, ...] = ("OPF#94", "CON#24", "CON#26")
MIN_COVERAGE_PCT = 85.0


@dataclass(frozen=True)
class GateBActivationConfig:
    dry_run: bool = True
    live_merge_enabled: bool = False
    namespace: str = TEMPORAL_NAMESPACE
    schedule_id: str = SCHEDULE_ID
    interval_seconds: int = SWEEP_INTERVAL_SECONDS
    source: str = "default:dry_run"


def _parse_bool(raw: str | None) -> bool | None:
    if raw is None:
        return None
    val = raw.strip().lower()
    if val in {"1", "true", "yes", "on"}:
        return True
    if val in {"0", "false", "no", "off"}:
        return False
    return None


def _normalize_pr_key(item: Any) -> str:
    if isinstance(item, (tuple, list)) and len(item) == 2:
        return f"{str(item[0]).strip().upper()}#{int(item[1])}"
    if isinstance(item, dict):
        repo = str(item.get("repo") or item.get("repository") or "").strip().upper().split("/")[-1]
        num = item.get("number") or item.get("pr_number") or item.get("pr")
        if repo and num is not None:
            return f"{repo}#{int(num)}"
    text = re.sub(r"\s+", "", str(item).strip().upper())
    return text.split("/")[-1] if "/" in text else text


def load_gate_b_config(env: Mapping[str, str] | None = None) -> GateBActivationConfig:
    """Load Gate B activation config; defaults to dry-run unless explicitly switched on via config."""
    source_env = os.environ if env is None else env
    live_flag = _parse_bool(source_env.get("GATE_B_LIVE_MERGE"))
    dry_flag = _parse_bool(source_env.get("GATE_B_DRY_RUN"))

    live_enabled = bool(live_flag is True and dry_flag is not True)
    return GateBActivationConfig(
        dry_run=not live_enabled,
        live_merge_enabled=live_enabled,
        namespace=source_env.get("TEMPORAL_NAMESPACE", TEMPORAL_NAMESPACE),
        schedule_id=SCHEDULE_ID,
        interval_seconds=SWEEP_INTERVAL_SECONDS,
        source="config:GATE_B_LIVE_MERGE" if live_enabled else "default:dry_run",
    )


def build_gate_b_schedule(namespace: str = TEMPORAL_NAMESPACE) -> dict[str, Any]:
    """Build the 30-minute Temporal schedule specification for gate-b-automerge-sweep."""
    return {
        "id": SCHEDULE_ID,
        "schedule_id": SCHEDULE_ID,
        "namespace": namespace,
        "interval": SWEEP_INTERVAL,
        "interval_seconds": SWEEP_INTERVAL_SECONDS,
        "spec": {"intervals": [{"every": SWEEP_INTERVAL}]},
    }


async def register_gate_b_schedule(client: Any, namespace: str = TEMPORAL_NAMESPACE) -> Any:
    """Register the gate-b-automerge-sweep schedule on the given Temporal client."""
    schedule = build_gate_b_schedule(namespace=namespace)
    return await client.create_schedule(SCHEDULE_ID, schedule)


def record_live_merge_switch(
    recorder: Callable[[dict[str, Any]], Any] | None,
    *,
    source: str,
    switched_at: str | None = None,
    baseline_prs: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Record the live-merge activation switch with ISO-8601 timestamp and source."""
    record = {
        "event": "gate_b_live_merge_switch",
        "switched_at": switched_at or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": source,
        "baseline_prs": list(baseline_prs or REQUIRED_DRY_RUN_BASELINE_PRS),
    }
    if callable(recorder):
        recorder(record)
    return record


def _check_merge_gates(gates: Mapping[str, Any] | None) -> list[str]:
    if not gates:
        return ["gates_missing"]
    reasons: list[str] = []
    if not gates.get("ci_green"):
        reasons.append("ci_not_green")
    if float(gates.get("bundle_line_coverage", 0.0)) < MIN_COVERAGE_PCT:
        reasons.append("bundle_coverage_below_85")
    mod_cov = gates.get("module_line_coverage") or {}
    for mod, pct in mod_cov.items():
        if float(pct) < MIN_COVERAGE_PCT:
            reasons.append(f"module_coverage_below_85:{mod}")
    if not gates.get("tests_intact"):
        reasons.append("tests_not_intact")
    if not gates.get("cumulative_regression_green"):
        reasons.append("cumulative_regression_red")
    if int(gates.get("open_blockers", 0)) > 0:
        reasons.append("open_blockers_present")
    return reasons


def resolve_gate_b_execution_mode(
    config: GateBActivationConfig,
    baseline_results: Mapping[str, Any],
    *,
    gates: Mapping[str, Any] | None = None,
    kaneo_recorder: Callable[[dict[str, Any]], Any] | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    """Determine whether Gate B runs in dry-run or live-merge mode."""
    reasons: list[str] = []
    normalized_baseline = {_normalize_pr_key(k): bool(v) for k, v in (baseline_results or {}).items()}
    missing_or_red = [pr for pr in REQUIRED_DRY_RUN_BASELINE_PRS if not normalized_baseline.get(pr, False)]
    if missing_or_red:
        reasons.append(f"baseline_dry_run_incomplete:{','.join(missing_or_red)}")

    if not config.live_merge_enabled or config.dry_run:
        reasons.append("config_dry_run")

    if gates is not None:
        reasons.extend(_check_merge_gates(gates))

    if reasons:
        return {
            "live_merge": False,
            "live_merge_allowed": False,
            "dry_run": True,
            "reasons": reasons,
            "kaneo_record": None,
        }

    kaneo_record = record_live_merge_switch(
        kaneo_recorder,
        source=source or config.source,
        baseline_prs=REQUIRED_DRY_RUN_BASELINE_PRS,
    )
    return {
        "live_merge": True,
        "live_merge_allowed": True,
        "dry_run": False,
        "reasons": [],
        "kaneo_record": kaneo_record,
    }


def run_gate_b_sweep(
    prs: Iterable[Mapping[str, Any]],
    *,
    config: GateBActivationConfig | None = None,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    """Run a Gate B sweep over candidate PRs, invoking gate_b.evaluate_and_execute_gate_b."""
    cfg = config or load_gate_b_config()
    results: list[dict[str, Any]] = []
    for pr in prs:
        res = evaluate_and_execute_gate_b(
            repo=str(pr.get("repo") or pr.get("repository") or ""),
            pr_number=int(pr.get("number") or pr.get("pr_number") or 0),
            dry_run=cfg.dry_run,
            **kwargs,
        )
        results.append(res)
    return results


def handle_pr_check_event(
    event: Mapping[str, Any],
    *,
    config: GateBActivationConfig | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Handle a GitHub PR check_suite/check_run event; invoke Gate B only on completed success."""
    cfg = config or load_gate_b_config()
    action = str(event.get("action") or "").strip().lower()
    conclusion = str(event.get("conclusion") or "").strip().lower()
    if action != "completed" or conclusion != "success":
        return {
            "decision": "skipped",
            "dry_run": True,
            "merged": False,
            "live_merge_executed": False,
            "reason": f"ignored_check_event:{action}:{conclusion}",
        }
    return evaluate_and_execute_gate_b(
        repo=str(event.get("repo") or event.get("repository") or ""),
        pr_number=int(event.get("pr_number") or event.get("number") or 0),
        dry_run=cfg.dry_run,
        **kwargs,
    )
