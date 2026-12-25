"""Dedicated Gate A control-plane worker (task queue 'gate-a', concurrency <= 2, watcher + 30m sweep)."""

from __future__ import annotations

import hashlib
import json
import pathlib
from typing import Any, Callable

from .gate_a_automation import GateAAutomationWorkflow, run_gate_a_activity

GATE_A_TASK_QUEUE = "gate-a"
GATE_A_MAX_CONCURRENCY = 2
GATE_A_SWEEP_INTERVAL_S = 1800  # 30 minutes


def build_gate_a_worker_spec() -> dict[str, Any]:
    """Return the Temporal worker specification for chief-orch-worker@gate-a."""
    return {
        "task_queue": GATE_A_TASK_QUEUE,
        "workflows": [GateAAutomationWorkflow],
        "activities": [run_gate_a_activity],
        "max_concurrent_activities": GATE_A_MAX_CONCURRENCY,
        "sweep_interval_s": GATE_A_SWEEP_INTERVAL_S,
    }


def compute_draft_sha256(draft_path: pathlib.Path) -> str:
    """Compute the 64-hex SHA-256 of a draft file used as the idempotent Temporal workflow ID."""
    return hashlib.sha256(draft_path.read_bytes()).hexdigest()


def _approved_shas(approvals_path: pathlib.Path) -> set[str]:
    if not approvals_path.exists():
        return set()
    try:
        data = json.loads(approvals_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return set()
    if not isinstance(data, dict):
        return set()
    return {
        str(v.get("order_sha256", "")).lower()
        for v in data.values()
        if isinstance(v, dict) and v.get("order_sha256")
    }


def scan_intake_folder_once(
    orders_dir: pathlib.Path,
    approvals_path: pathlib.Path,
    *,
    starter: Callable[[str, pathlib.Path], Any],
) -> list[dict[str, str]]:
    """Scan intake folder for unapproved order drafts and start GateAAutomationWorkflow with id=draft_sha256."""
    if not orders_dir.is_dir():
        return []
    approved = _approved_shas(approvals_path)
    started: list[dict[str, str]] = []
    for path in sorted(orders_dir.glob("*.md")):
        if path.name.endswith(".card.md") or path.name.startswith("._"):
            continue
        sha = compute_draft_sha256(path)
        if sha in approved:
            continue
        starter(sha, path)
        started.append({"workflow_id": sha, "draft_path": str(path), "task_queue": GATE_A_TASK_QUEUE})
    return started
