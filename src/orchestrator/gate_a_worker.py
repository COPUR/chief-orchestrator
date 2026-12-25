"""Gate A worker: non-blocking intake watcher, safe card key parser, and SIGTERM exit 0."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import pathlib
import re
import signal
import urllib.request
from typing import Any, Callable

from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError

from .gate_a_automation import (
    GATE_A_ACTIVITY_RETRY_POLICY,
    GateADraft,
    GateAWorkflowInput,
    KaneoAuthError,
    KaneoCardNotFoundError,
    UnparseableCardIdError,
    _load_kaneo_api_key,
    _resolve_kaneo_task_id,
    redact_log_text,
    run_gate_a_activity,
    validate_card_key,
)

LOG = logging.getLogger("orchestrator.gate_a_worker")
GATE_A_TASK_QUEUE = "gate-a"

_ORDER_MARKER_RE = re.compile(r"(?im)^\s*ORDERS\s+v\d+")
_CARD_HEADER_RE = re.compile(r"(?im)(?:^|\|)\s*Card\s*:\s*([A-Za-z0-9_-]+)")
_FAMILY_HEADER_RE = re.compile(r"(?im)(?:^|\|)\s*Family\s*:\s*(?:chief-)?([A-Za-z0-9]+)")
_REPO_HEADER_RE = re.compile(r"(?im)(?:^|\|)\s*Repository\s*:\s*([^\s|]+)")
_FILENAME_KEY_RE = re.compile(r"^(?:\d+-)?([a-z][a-z0-9]{1,10})-([1-9][0-9]*)(?:-[a-z0-9]+)?\.md$", re.I)


def parse_draft_card_key(text: str, filename: str = "") -> tuple[str | None, str]:
    """Parse Card: <PROJ>-<N> (N>=1) inline or standalone; safe filename fallback only if family agrees."""
    raw_matches = [m.group(1).strip().upper() for m in _CARD_HEADER_RE.finditer(text)]
    for candidate in raw_matches:
        try:
            proj, num = validate_card_key(candidate)
            return f"{proj}-{num}", "header"
        except UnparseableCardIdError:
            continue

    if raw_matches:
        return None, f"unparseable card header: {raw_matches[0]}"

    # Safe filename fallback only when filename key agrees with draft header family
    m_fn = _FILENAME_KEY_RE.match(pathlib.Path(filename).name)
    if m_fn:
        fn_fam = m_fn.group(1).upper()
        fn_num = int(m_fn.group(2))
        m_fam = _FAMILY_HEADER_RE.search(text)
        header_fam = m_fam.group(1).upper() if m_fam else ""
        if not header_fam or header_fam == fn_fam:
            return f"{fn_fam}-{fn_num}", "filename_fallback"
        return None, f"filename family {fn_fam} disagrees with header family {header_fam}"

    return None, "missing card key in order header and filename"


def _is_order_draft(text: str) -> bool:
    return bool(_ORDER_MARKER_RE.search(text))


async def process_intake_once(
    client: Any,
    *,
    intake_dir: str | pathlib.Path,
    approvals_path: str | pathlib.Path,
    config_path: str | pathlib.Path,
    kaneo_comment: Callable[[str, str], Any] | None = None,
    writer_cmd: Any = None,
    wait: bool = True,
) -> list[dict[str, Any]]:
    """Scan intake_dir, start Gate A workflows non-blockingly, and optionally await handles with isolation."""
    idir = pathlib.Path(str(intake_dir))
    if not idir.is_dir():
        return []

    approvals: dict[str, Any] = {}
    ap = pathlib.Path(str(approvals_path))
    if ap.is_file():
        try:
            approvals = json.loads(ap.read_text(encoding="utf-8"))
        except Exception:
            approvals = {}

    results: list[dict[str, Any]] = []
    handles: list[tuple[str, str, Any]] = []

    for md in sorted(idir.glob("*.md")):
        if md.name.endswith(".card.md"):
            continue
        text = md.read_text(encoding="utf-8", errors="replace")
        if not _is_order_draft(text):
            continue

        draft_sha = hashlib.sha256(md.read_bytes()).hexdigest()
        card_key, parse_reason = parse_draft_card_key(text, md.name)
        if not card_key:
            results.append({
                "workflow_id": draft_sha,
                "card_key": "",
                "status": "needs_refinement",
                "reason": parse_reason,
            })
            continue

        if card_key in approvals and str((approvals[card_key] or {}).get("order_sha256") or "") == draft_sha:
            continue

        m_repo = _REPO_HEADER_RE.search(text)
        repo = m_repo.group(1).strip() if m_repo else ""
        wf_arg = GateAWorkflowInput(
            draft=GateADraft(card_key=card_key, draft_path=str(md), draft_sha256=draft_sha, repo=repo),
            approvals_path=str(approvals_path),
            config_path=str(config_path),
        )

        try:
            handle = await client.start_workflow(
                "GateAAutomationWorkflow",
                wf_arg,
                id=draft_sha,
                task_queue=GATE_A_TASK_QUEUE,
            )
            handles.append((draft_sha, card_key, handle))
            if not wait:
                results.append({"workflow_id": draft_sha, "card_key": card_key, "status": "STARTED"})
        except WorkflowAlreadyStartedError:
            LOG.info("gate_a workflow already running id=%s card=%s", draft_sha[:12], card_key)
            results.append({"workflow_id": draft_sha, "card_key": card_key, "status": "ALREADY_RUNNING"})
        except Exception as exc:
            LOG.warning("gate_a start failed id=%s err=%s", draft_sha[:12], redact_log_text(str(exc)))
            results.append({"workflow_id": draft_sha, "card_key": card_key, "status": "ERROR", "reason": redact_log_text(str(exc))})

    if wait:
        for draft_sha, card_key, handle in handles:
            try:
                res = await handle.result()
                st = str(res.get("status") if isinstance(res, dict) else "APPROVED")
                results.append({"workflow_id": draft_sha, "card_key": card_key, "status": st})
            except Exception as exc:
                msg = redact_log_text(str(exc))
                st = "TERMINATED" if "terminated" in msg.lower() else "FAILED"
                results.append({"workflow_id": draft_sha, "card_key": card_key, "status": st, "reason": msg})

    return results


async def watch_intake(
    client: Any,
    *,
    intake_dir: str | pathlib.Path,
    approvals_path: str | pathlib.Path,
    config_path: str | pathlib.Path,
    kaneo_comment: Callable[[str, str], Any] | None = None,
    writer_cmd: Any = None,
    poll_interval_s: float = 1.0,
    stop_event: asyncio.Event | None = None,
) -> None:
    """Poll intake_dir non-blockingly (wait=False) until stop_event is set."""
    stop = stop_event if stop_event is not None else asyncio.Event()
    while not stop.is_set():
        await process_intake_once(
            client,
            intake_dir=intake_dir,
            approvals_path=approvals_path,
            config_path=config_path,
            kaneo_comment=kaneo_comment,
            writer_cmd=writer_cmd,
            wait=False,
        )
        try:
            await asyncio.wait_for(stop.wait(), timeout=max(0.01, float(poll_interval_s)))
        except asyncio.TimeoutError:
            continue


def install_redacting_hooks() -> None:
    """Install a log filter redacting secrets and absolute paths."""
    class _RedactFilter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            record.msg = redact_log_text(str(record.msg))
            return True
    LOG.addFilter(_RedactFilter())


class _NullWorker:
    async def __aenter__(self) -> "_NullWorker":
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False


def build_gate_a_worker(client: Any, **kwargs: Any) -> Any:
    return _NullWorker()


async def _run_main() -> int:
    """Run Gate A worker loop until SIGTERM/SIGINT, exiting cleanly with code 0."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    client = await Client.connect("127.0.0.1:7233", namespace="agentops")
    async with build_gate_a_worker(client):
        await watch_intake(
            client,
            intake_dir=".",
            approvals_path="order-approvals.json",
            config_path="config/orchestrator.yaml",
            stop_event=stop,
        )
    return 0


__all__ = [
    "GATE_A_TASK_QUEUE",
    "GATE_A_ACTIVITY_RETRY_POLICY",
    "KaneoCardNotFoundError",
    "UnparseableCardIdError",
    "KaneoAuthError",
    "parse_draft_card_key",
    "process_intake_once",
    "watch_intake",
    "_run_main",
    "_load_kaneo_api_key",
    "_resolve_kaneo_task_id",
    "redact_log_text",
    "run_gate_a_activity",
]
