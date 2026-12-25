"""Dedicated Gate A control-plane worker (task queue 'gate-a', concurrency <= 2, watcher + 30m sweep)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import pathlib
import re
import subprocess
from typing import Any, Callable

import yaml
from temporalio.worker import Worker

from .gate_a_adapters import build_adapter_registry_from_config
from .gate_a_automation import (
    AdapterRegistry,
    CardDraft,
    GateAAutomationWorkflow,
    GateAChecklistInput,
    execute_gate_a,
    load_roles_config_from_yaml,
    run_gate_a_activity,
    set_gate_a_runtime_hooks,
)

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


def _default_kaneo_comment(card_key: str, body: str) -> None:
    """Default Kaneo decision comment callback when none is injected."""
    # In production on the VM, this delegates to Kaneo HTTP client when configured.
    _ = (card_key, body)


def _make_cmd_writer(writer_cmd: list[str]) -> Callable[[pathlib.Path, str, str], None]:
    def _invoke(approvals_path: pathlib.Path, card_key: str, order_sha256: str) -> None:
        import os

        if approvals_path.exists() and approvals_path.stat().st_uid == os.geteuid():
            os.chmod(approvals_path, 0o644)
        try:
            subprocess.run(
                [*writer_cmd, str(approvals_path), card_key, order_sha256],
                shell=False,
                check=True,
                timeout=30,
            )
        finally:
            if approvals_path.exists() and approvals_path.stat().st_uid == os.geteuid():
                os.chmod(approvals_path, 0o444)

    return _invoke


def build_gate_a_worker(client: Any, **overrides: Any) -> Worker:
    """Build a Temporal Worker bound to task queue 'gate-a' with concurrency <= 2."""
    config_path = overrides.get("config_path")
    registry: AdapterRegistry | None = overrides.get("registry")
    if registry is None and config_path:
        cfg_data = yaml.safe_load(pathlib.Path(config_path).read_text(encoding="utf-8")) or {}
        registry = build_adapter_registry_from_config(cfg_data)

    kaneo_cb = overrides.get("kaneo_comment") or _default_kaneo_comment
    writer_cmd = overrides.get("writer_cmd")
    approval_writer = _make_cmd_writer(list(writer_cmd)) if writer_cmd else None

    set_gate_a_runtime_hooks(
        registry=registry,
        kaneo_comment=kaneo_cb,
        approval_writer=approval_writer,
    )
    return Worker(
        client,
        task_queue=GATE_A_TASK_QUEUE,
        workflows=[GateAAutomationWorkflow],
        activities=[run_gate_a_activity],
        max_concurrent_activities=GATE_A_MAX_CONCURRENCY,
    )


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


def _parse_draft_file(draft_path: pathlib.Path, sha: str) -> CardDraft:
    text = draft_path.read_text(encoding="utf-8")
    card_m = re.search(r"(?im)^Card:\s*([A-Z]+-\d+)", text)
    card_key = card_m.group(1).upper() if card_m else draft_path.stem.split("-")[0].upper() + "-0"
    family = card_key.split("-", 1)[0]
    repo_m = re.search(r"(?im)^Repository:\s*(\S+)", text)
    target_repo = repo_m.group(1).strip() if repo_m else "COPUR/chief-orchestrator"
    feat_m = re.search(r"(?im)^(?:Feature file|Gherkin):\s*(\S+)", text)
    feature_path = feat_m.group(1).strip() if feat_m else ""
    return CardDraft(
        card_key=card_key,
        family=family,
        target_repo=target_repo,
        order_sha256=sha,
        feature_path=feature_path,
        aidlc_required=False,
        aidlc_evidence_present=False,
        dependencies=[],
        done_dependencies=[],
        mapping_chain_complete=True,
    )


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


async def process_intake_once(
    client: Any,
    *,
    intake_dir: str | pathlib.Path,
    approvals_path: str | pathlib.Path,
    config_path: str | pathlib.Path,
    kaneo_comment: Callable[[str, str], None] | None = None,
    writer_cmd: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Start GateAAutomationWorkflow on 'gate-a' for every unapproved draft and wait for completion."""
    cfg_p = pathlib.Path(config_path)
    cfg_data = yaml.safe_load(cfg_p.read_text(encoding="utf-8")) or {}
    roles = load_roles_config_from_yaml(cfg_p)
    registry = build_adapter_registry_from_config(cfg_data)

    # Fail closed immediately if configured providers are not registered (e.g. stub when allow_stub=False)
    try:
        registry.resolve(roles.gate_a_checker.provider)
        registry.resolve(roles.subagent_worker.provider)

        set_gate_a_runtime_hooks(
            registry=registry,
            kaneo_comment=kaneo_comment or _default_kaneo_comment,
            approval_writer=_make_cmd_writer(list(writer_cmd)) if writer_cmd else None,
        )
        orders_dir = pathlib.Path(intake_dir)
        app_path = pathlib.Path(approvals_path)
        approved = _approved_shas(app_path)
        results: list[dict[str, Any]] = []

        if not orders_dir.is_dir():
            return results

        for path in sorted(orders_dir.glob("*.md")):
            if path.name.endswith(".card.md") or path.name.startswith("._"):
                continue
            sha = compute_draft_sha256(path)
            if sha in approved:
                continue
            draft = _parse_draft_file(path, sha)
            inp = GateAChecklistInput(
                draft=draft,
                roles=roles,
                approvals_path=str(app_path),
                config_path=str(cfg_p),
                max_retries=2,
            )
            res = await client.execute_workflow(
                GateAAutomationWorkflow.run,
                inp,
                id=sha,
                task_queue=GATE_A_TASK_QUEUE,
            )
            results.append(
                {
                    "workflow_id": sha,
                    "task_queue": GATE_A_TASK_QUEUE,
                    "status": res.get("status", "UNKNOWN"),
                    "card_key": draft.card_key,
                }
            )
        return results
    finally:
        set_gate_a_runtime_hooks()


async def watch_intake(
    client: Any,
    *,
    intake_dir: str | pathlib.Path,
    approvals_path: str | pathlib.Path,
    config_path: str | pathlib.Path,
    kaneo_comment: Callable[[str, str], None] | None = None,
    writer_cmd: list[str] | None = None,
    poll_interval_s: float = 2.0,
    stop_event: asyncio.Event | None = None,
) -> None:
    """Event watcher reacting to new drafts in intake_dir plus a sweep every GATE_A_SWEEP_INTERVAL_S seconds."""
    seen: set[str] = set()
    elapsed = 0.0
    while stop_event is None or not stop_event.is_set():
        orders_dir = pathlib.Path(intake_dir)
        current = {p.name for p in orders_dir.glob("*.md") if not p.name.endswith(".card.md") and not p.name.startswith("._")} if orders_dir.is_dir() else set()
        if (current - seen) or elapsed >= GATE_A_SWEEP_INTERVAL_S:
            await process_intake_once(
                client,
                intake_dir=intake_dir,
                approvals_path=approvals_path,
                config_path=config_path,
                kaneo_comment=kaneo_comment,
                writer_cmd=writer_cmd,
            )
            seen = current
            elapsed = 0.0
        await asyncio.sleep(poll_interval_s)
        elapsed += poll_interval_s


if __name__ == "__main__":  # pragma: no cover
    print("chief-orch-worker@gate-a entry point ready")
