"""Dedicated Gate A control-plane worker (task queue 'gate-a', concurrency <= 2, watcher + 30m sweep)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
import hashlib
import json
import logging
import os
import pathlib
import re
import signal
import subprocess
import sys
import threading
import traceback
import urllib.error
import urllib.request
from typing import Any, Callable

import yaml
from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.worker import Worker

from . import config as _cfg_mod
from .mask import mask as _mask_secret

from .gate_a_adapters import build_adapter_registry_from_config
from .gate_a_automation import (
    AdapterRegistry,
    CardDraft,
    GateAAutomationWorkflow,
    GateAChecklistInput,
    KaneoCardNotFoundError,
    UnparseableCardIdError,
    get_gate_a_runtime_hooks,
    load_roles_config_from_yaml,
    run_gate_a_activity,
    set_gate_a_runtime_hooks,
    validate_card_key,
)


class UnknownProjectError(RuntimeError):
    """Raised when a card's project key is not configured in kaneo.expected_owners (e.g. on-hold AOUI)."""

GATE_A_TASK_QUEUE = "gate-a"
GATE_A_MAX_CONCURRENCY = 2
GATE_A_SWEEP_INTERVAL_S = 1800  # 30 minutes
GATE_A_RECONCILE_INTERVAL_S = 15
DEFAULT_PRIVILEGED_WRITER_CMD = ["sudo", "-n", "/opt/agent-host/bin/gate-a-approve"]


def build_gate_a_worker_spec() -> dict[str, Any]:
    """Return the Temporal worker specification for chief-orch-worker@gate-a."""
    return {
        "task_queue": GATE_A_TASK_QUEUE,
        "workflows": [GateAAutomationWorkflow],
        "activities": [run_gate_a_activity],
        "max_concurrent_activities": GATE_A_MAX_CONCURRENCY,
        "sweep_interval_s": GATE_A_SWEEP_INTERVAL_S,
    }


_LOG_REDACT_PATTERNS = (
    re.compile(r"(?:/[A-Za-z0-9_.-]+){2,}"),
    re.compile(r"~/[^\s'\",;:]+"),
    re.compile(r"\b(?:" + "a" + "li" + r"|[c\u00e7]" + "opur" + r")\b", re.I),
    re.compile(r"\b(?:istanbul|ankara|dubai|t[u\u00fc]rkiye|turkey)\b", re.I),
)


def redact_log_text(text: str) -> str:
    """Redact home dirs, absolute paths, location names, and owner names from log text."""
    out = str(text)
    home = os.path.expanduser("~")
    if home and home != "~":
        out = out.replace(home, "[REDACTED_PATH]")
    for pat in _LOG_REDACT_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


class _RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact_log_text(record.getMessage())
        record.args = ()
        return True


class _RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact_log_text(super().format(record))


def _redacting_excepthook(exc_type: type[BaseException], exc_val: BaseException, exc_tb: Any) -> None:
    formatted = "".join(traceback.format_exception(exc_type, exc_val, exc_tb))
    sys.stderr.write(redact_log_text(formatted))
    sys.stderr.flush()


def _redacting_thread_excepthook(args: threading.ExceptHookArgs) -> None:
    _redacting_excepthook(args.exc_type, args.exc_value or Exception("thread error"), args.exc_traceback)


def install_redacting_hooks() -> None:
    sys.excepthook = _redacting_excepthook
    threading.excepthook = _redacting_thread_excepthook


_LOGGER = logging.getLogger("orchestrator.gate_a_worker")
_LOGGER.addFilter(_RedactingFilter())


def _load_kaneo_api_key(env: dict[str, str]) -> str:
    if env.get("kaneo_api_key"):
        return env["kaneo_api_key"]
    candidates = [pathlib.Path(env.get("kaneo_env_file") or "")]
    cred_dir = env.get("credentials_dir") or ""
    if cred_dir:
        candidates.append(pathlib.Path(cred_dir) / "kaneo_bot_env")
    for p in candidates:
        if not p.is_file():
            continue
        try:
            content = p.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in content.splitlines():
            line = line.strip()
            if line.startswith("KANEO_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _project_id_from_config(cfg_path: str, family_slug: str) -> str:
    p = pathlib.Path(cfg_path)
    if not p.is_file():
        return ""
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    owners = (data.get("kaneo") or {}).get("expected_owners") or {}
    for pid, meta in owners.items():
        if isinstance(meta, dict) and str(meta.get("project", "")).upper() == family_slug.upper():
            return str(pid)
    return ""


def compute_gate_a_activity_timeout_s(cfg_data: dict[str, Any]) -> int:
    """Compute max configured provider timeout_s (floor 60s)."""
    gate_a = cfg_data.get("gate_a") or {}
    providers = gate_a.get("providers") or {}
    max_t = 60
    for pcfg in providers.values():
        if isinstance(pcfg, dict):
            try:
                max_t = max(max_t, int(pcfg.get("timeout_s") or 0))
            except (TypeError, ValueError):
                pass
    return max_t


def effective_gate_a_activity_timeout_s(cfg_data: dict[str, Any]) -> int:
    """Compute Temporal activity start_to_close_timeout with headroom above provider timeout_s (300s..900s)."""
    provider_t = compute_gate_a_activity_timeout_s(cfg_data)
    return min(900, max(300, provider_t * 2 + 60))


_TRANSIENT_TIMEOUT_MARKERS = (
    "timeouterror",
    "timed out",
    "starttoclose",
    "scheduletoclose",
    "provider_timeout",
    "deadlineexceeded",
)


def _is_transient_timeout_error(exc_or_reason: BaseException | str) -> bool:
    if isinstance(exc_or_reason, (TimeoutError, asyncio.TimeoutError)):
        return True
    cur: BaseException | None = exc_or_reason if isinstance(exc_or_reason, BaseException) else None
    while cur is not None:
        if isinstance(cur, (TimeoutError, asyncio.TimeoutError)):
            return True
        if any(m in f"{type(cur).__name__}: {cur}".lower() for m in _TRANSIENT_TIMEOUT_MARKERS):
            return True
        cur = cur.__cause__ or cur.__context__
    text = str(exc_or_reason or "").lower()
    return any(m in text for m in _TRANSIENT_TIMEOUT_MARKERS)


def _resolve_kaneo_task_id(
    base_url: str,
    api_key: str,
    card_key_or_pid: str,
    cfg_path_or_card: str = "",
    *,
    cfg_path: str = "",
    task_id: str = "",
    getter: Callable[[str], tuple[int, dict[str, Any]]] | None = None,
) -> str:
    """Resolve Kaneo task ID via explicit TaskId or project tasks (top-level/wrapped columns, plannedTasks, archivedTasks)."""
    # Support both (base_url, api_key, card_key, cfg_path=...) and (base_url, api_key, project_id, card_key, ...)
    if "-" in card_key_or_pid and not cfg_path_or_card.count("-"):
        card_key = card_key_or_pid
        effective_cfg = cfg_path or cfg_path_or_card
        proj, _, num_str = card_key.partition("-")
        pid = _project_id_from_config(effective_cfg, proj) if effective_cfg else ""
    else:
        pid = card_key_or_pid
        card_key = cfg_path_or_card
        proj, _, num_str = card_key.partition("-")

    headers = {"x-api-key": api_key} if api_key else {}

    def _http_get(url: str) -> tuple[int, dict[str, Any]]:
        import time as _time
        backoffs = (0.05, 0.1)
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                if getter is not None:
                    st, payload = getter(url)
                else:
                    req = urllib.request.Request(url, headers=headers, method="GET")
                    with urllib.request.urlopen(req, timeout=15) as resp:
                        st, payload = int(getattr(resp, "status", 200)), json.loads(resp.read().decode("utf-8"))
                if st == 503 and attempt < 2:
                    _time.sleep(backoffs[attempt])
                    continue
                return st, payload
            except urllib.error.HTTPError as exc:
                if exc.code == 503 and attempt < 2:
                    last_exc = exc
                    _time.sleep(backoffs[attempt])
                    continue
                raise
        raise RuntimeError(f"Kaneo HTTP 503 exhausted retries: {last_exc}")

    if task_id:
        try:
            st, obj = _http_get(f"{base_url.rstrip('/')}/api/task/{task_id}")
            if st == 200 and isinstance(obj, dict) and str(obj.get("number", "")) == num_str:
                return str(obj.get("id") or task_id)
        except Exception:
            pass

    if not pid:
        raise UnknownProjectError(f"project {proj!r} is not configured in kaneo.expected_owners (no 404 fallback)")
    try:
        page = 1
        total_pages = 1
        while page <= total_pages:
            _, data = _http_get(f"{base_url.rstrip('/')}/api/task/tasks/{pid}?page={page}&limit=100")
            root_obj = data.get("data", data) if isinstance(data, dict) else {}
            if not isinstance(root_obj, dict):
                root_obj = {}
            candidates: list[dict[str, Any]] = []
            for col in (root_obj.get("columns") or []):
                if isinstance(col, dict):
                    candidates.extend(t for t in (col.get("tasks") or []) if isinstance(t, dict))
            for bucket in ("plannedTasks", "archivedTasks"):
                candidates.extend(t for t in (root_obj.get(bucket) or []) if isinstance(t, dict))
            for t in candidates:
                if str(t.get("number", "")) == num_str and t.get("id"):
                    return str(t["id"])
            pag = (data.get("pagination") or root_obj.get("pagination") or {}) if isinstance(data, dict) else {}
            try:
                total_pages = max(1, int(pag.get("totalPages") or 1))
            except (TypeError, ValueError):
                total_pages = 1
            page += 1
        raise KaneoCardNotFoundError(f"kaneo task not found for {card_key} in project {pid}")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise KaneoCardNotFoundError(f"kaneo task not found (HTTP 404) for {card_key}") from exc
        raise


def _default_kaneo_comment(card_key: str, body: str) -> None:
    """Default Kaneo decision comment callback via linux-agent-bot HTTP API."""
    env = _cfg_mod.gate_a_runtime_env()
    base_url = env["kaneo_api_url"].rstrip("/")
    api_key = _load_kaneo_api_key(env)
    task_id = _resolve_kaneo_task_id(base_url, api_key, card_key, cfg_path=env.get("config_path", ""))
    payload = json.dumps({"taskId": task_id, "comment": redact_log_text(body)}).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["x-api-key"] = api_key
    req = urllib.request.Request(f"{base_url}/api/activity/comment", data=payload, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        _ = resp.read()


def _make_cmd_writer(writer_cmd: list[str]) -> Callable[[pathlib.Path, str, str], None]:
    def _invoke(approvals_path: pathlib.Path, card_key: str, order_sha256: str) -> None:
        import os

        if approvals_path.exists() and approvals_path.stat().st_uid == os.geteuid() and writer_cmd[0] != "sudo":
            os.chmod(approvals_path, 0o644)
        try:
            subprocess.run(
                [*writer_cmd, str(approvals_path), card_key, order_sha256],
                shell=False,
                check=True,
                timeout=30,
            )
        finally:
            if approvals_path.exists() and approvals_path.stat().st_uid == os.geteuid() and writer_cmd[0] != "sudo":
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
    writer_cmd = overrides.get("writer_cmd") or DEFAULT_PRIVILEGED_WRITER_CMD
    approval_writer = _make_cmd_writer(list(writer_cmd))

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
        graceful_shutdown_timeout=timedelta(seconds=20),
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


def _resolve_context_draft(draft: Any, cfg_data: dict[str, Any] | None) -> Any:
    """Resolve a CON order's Context before Gate A; leave orders without context metadata unchanged."""
    if draft is None or isinstance(draft, dict):
        return draft
    family = str(getattr(draft, "family", "") or "").upper()
    key = str(getattr(draft, "card_key", "") or "").upper()
    if family != "CON" and not key.startswith("CON-"):
        return draft
    source = str(getattr(draft, "source_order_path", "") or "")
    if not source:
        return draft
    from . import ev_pnc_registry as ev

    text = pathlib.Path(source).read_text(encoding="utf-8")
    resolved = ev.resolve_text(text, cfg_data, companion=getattr(draft, "card_text", None) or "")
    if resolved is None:
        target = str(getattr(draft, "target_repo", "") or "")
        if ev.is_ev_pnc_repo(target):
            known = ev.all_repos(cfg_data if isinstance(cfg_data, dict) and cfg_data.get("ev_pnc") else None)
            if target not in set(known.values()):
                raise ev.ContextResolutionError(
                    f"unregistered_ev_pnc_repo: {target}; register the new repository in the same change"
                )
        return draft
    return replace(draft, target_repo=resolved)


def _parse_draft_file(draft_path: pathlib.Path, sha: str) -> CardDraft | None:
    text = draft_path.read_text(encoding="utf-8")
    is_order = bool(re.search(r"(?im)^(?:ORDERS\s+v\d+|Card:|Family:|Repository:)", text))
    if not is_order:
        return None

    card_line_m = re.search(r"(?im)^Card:\s*(\S+)", text)
    if not card_line_m:
        raise UnparseableCardIdError(f"missing valid Card: line in {draft_path.name}")
    card_key = validate_card_key(card_line_m.group(1))

    fam_m = re.search(r"(?im)^Family:\s*(\S+)", text)
    family = fam_m.group(1).strip().upper() if fam_m else card_key.split("-", 1)[0]
    repo_m = re.search(r"(?im)^Repository:\s*(\S+)", text)
    target_repo = repo_m.group(1).strip() if repo_m else "COPUR/chief-orchestrator"
    feat_m = re.search(r"(?im)^(?:Feature file|Gherkin):\s*(\S+)", text)
    feature_path = feat_m.group(1).strip() if feat_m else ""
    mapping_ok = True
    for fld in ("UseCaseId", "FeatureSetId", "FeatureId"):
        fm = re.search(rf"(?im)^{fld}:\s*(.+)$", text)
        if fm and "unmapped" in fm.group(1).strip().lower():
            mapping_ok = False
    companion_card = draft_path.with_suffix(".card.md")
    try:
        card_text = companion_card.read_text(encoding="utf-8") if companion_card.is_file() else ""
    except OSError as exc:
        _LOGGER.warning("companion card read failed: %s", redact_log_text(f"{type(exc).__name__}: {exc}"))
        card_text = ""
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
        mapping_chain_complete=mapping_ok,
        card_text=card_text,
        source_order_path=str(draft_path.resolve()),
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


def _load_quarantine(qpath: pathlib.Path | None) -> dict[str, str]:
    if qpath is None or not qpath.exists():
        return {}
    try:
        data = json.loads(qpath.read_text(encoding="utf-8"))
        return dict(data) if isinstance(data, dict) else {}
    except Exception:
        return {}


def default_quarantine_path(_approvals_path: str | pathlib.Path | None = None) -> pathlib.Path:
    """Return configurable writable quarantine path in runtime state dir via config.py (never inside approvals_path.parent)."""
    return _cfg_mod.gate_a_quarantine_path()


def _save_quarantine(qpath: pathlib.Path | None, data: dict[str, str]) -> None:
    if qpath is None:
        return
    try:
        qpath.parent.mkdir(parents=True, exist_ok=True)
        qpath.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    except OSError as exc:
        _LOGGER.warning("quarantine write failed: %s", redact_log_text(f"{type(exc).__name__}: {exc}"))


def _can_reconsider_as_debt(verdict: Any) -> bool:
    if not isinstance(verdict, dict) or str(verdict.get("status") or "").upper() != "BLOCKED":
        return False
    gaps = verdict.get("gaps") or []
    return not (isinstance(gaps, list) and "invalid_target_repo" in gaps)


async def _existing_gate_a_decision(
    client: Any, draft: CardDraft, sha: str, *, nonblocking: bool = False
) -> str | None:
    """Reconcile the latest Temporal review; return a skip status, or None when a review should start."""
    from temporalio.service import RPCError, RPCStatusCode
    from .gate_a_automation import (
        GATE_A_NEGATIVE_STATUSES,
        _update_gate_a_verdict,
        load_gate_a_verdicts,
        record_gate_a_rejection,
    )

    recorded = load_gate_a_verdicts().get(sha)
    if isinstance(recorded, dict) and str(recorded.get("status") or "").upper() in GATE_A_NEGATIVE_STATUSES:
        if not (nonblocking and _can_reconsider_as_debt(recorded)):
            return "recorded_rejection"

    handle = client.get_workflow_handle(sha)
    try:
        desc = await handle.describe()
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            return None
        raise
    status = desc.status.name if desc.status is not None else ""
    if status in ("RUNNING", "CONTINUED_AS_NEW"):
        return "already_started"
    if status == "COMPLETED":
        result = await client.get_workflow_handle(sha, run_id=desc.run_id).result()
        if not isinstance(result, dict):
            result = {"status": "needs_refinement", "reason": "Gate A returned no verdict"}
        verdict = str(result.get("status") or "").upper()
        if verdict == "APPROVED":
            return "already_reviewed"
        if verdict not in GATE_A_NEGATIVE_STATUSES:
            result = {"status": "needs_refinement", "reason": f"unexpected Gate A status {verdict}"}
        if nonblocking:
            retrying = isinstance(recorded, dict) and recorded.get("status") == "REVIEW_RETRY_NONBLOCKING"
            if retrying:
                return None
            if _can_reconsider_as_debt(result):
                _update_gate_a_verdict(
                    sha,
                    lambda old: {
                        "card_key": draft.card_key,
                        "status": "REVIEW_RETRY_NONBLOCKING",
                        "previous_status": verdict,
                    },
                )
                return None
            await asyncio.to_thread(record_gate_a_rejection, draft, result)
            return "recorded_rejection"
        gaps = result.get("gaps") or []
        legacy_provider_failure = (
            verdict == "BLOCKED"
            and bool(gaps)
            and all(str(g).startswith("provider_") for g in gaps)
            and not isinstance(recorded, dict)
        )
        if legacy_provider_failure:
            # One re-review for drafts rejected by the previous provider-envelope parser.
            _update_gate_a_verdict(sha, lambda old: old or {"card_key": draft.card_key, "status": "REVIEW_RETRY"})
            return None
        await asyncio.to_thread(record_gate_a_rejection, draft, result)
        return "recorded_rejection"
    if status in ("FAILED", "TIMED_OUT", "CANCELED", "TERMINATED"):
        if nonblocking and status in ("FAILED", "TIMED_OUT"):
            _update_gate_a_verdict(
                sha,
                lambda old: {
                    "card_key": draft.card_key,
                    "status": "REVIEW_RETRY_NONBLOCKING",
                    "previous_status": status,
                    "classification": "infra",
                },
            )
            return None
        await asyncio.to_thread(
            record_gate_a_rejection,
            draft,
            {"status": "needs_refinement", "reason": f"gate_a_workflow_{status.lower()}"},
        )
        return "recorded_rejection"
    return None


def _intake_snapshot(orders_dir: pathlib.Path) -> dict[str, tuple[int, int]]:
    snapshot: dict[str, tuple[int, int]] = {}
    if orders_dir.is_dir():
        for path in orders_dir.glob("*.md"):
            if path.name.startswith("._"):
                continue
            try:
                st = path.stat()
            except FileNotFoundError:
                continue
            snapshot[path.name] = (st.st_mtime_ns, st.st_size)
    return snapshot


async def process_intake_once(
    client: Any,
    *,
    intake_dir: str | pathlib.Path,
    approvals_path: str | pathlib.Path,
    config_path: str | pathlib.Path | None = None,
    quarantine_path: str | pathlib.Path | None = None,
    kaneo_comment: Callable[[str, str], None] | None = None,
    writer_cmd: list[str] | None = None,
    wait: bool = True,
    reconcile: bool = False,
) -> dict[str, Any]:
    """Start GateAAutomationWorkflow on 'gate-a' for every unapproved draft, isolating & quarantining per-order failures."""
    cfg_p = pathlib.Path(config_path) if config_path else None
    cfg_data = (yaml.safe_load(cfg_p.read_text(encoding="utf-8")) or {}) if (cfg_p and cfg_p.exists()) else {}
    expected_owners = (cfg_data.get("kaneo") or {}).get("expected_owners") or {}
    roles = load_roles_config_from_yaml(cfg_p) if cfg_p else {}
    activity_timeout_s = effective_gate_a_activity_timeout_s(cfg_data)

    orders_dir = pathlib.Path(intake_dir)
    app_path = pathlib.Path(approvals_path)
    q_path = pathlib.Path(quarantine_path) if quarantine_path else None
    approved = _approved_shas(app_path)
    raw_quarantined = _load_quarantine(q_path)
    quarantined = {k: v for k, v in raw_quarantined.items() if not _is_transient_timeout_error(str(v))}
    if len(quarantined) != len(raw_quarantined):
        _save_quarantine(q_path, quarantined)
    results: list[dict[str, Any]] = []
    quarantined_count = 0

    if not orders_dir.is_dir():
        return {"results": results, "quarantined": 0}

    paths = sorted(orders_dir.glob("*.md"))
    if reconcile:
        # Current work goes before older unapproved drafts.
        def _mtime(path: pathlib.Path) -> float:
            try:
                return path.stat().st_mtime
            except FileNotFoundError:
                return 0.0
        # Files written together are newest; among those, preserve name order within each minute.
        paths.sort(key=lambda path: (-int(_mtime(path) // 60), path.name))
    latest_drafts: dict[str, str] = {}
    if reconcile:
        # Approvals are keyed by card; an older revision must never overwrite a newer one.
        latest_meta: dict[str, tuple[float, str]] = {}
        for candidate in paths:
            if candidate.name.endswith(".card.md") or candidate.name.startswith("._"):
                continue
            try:
                csha = compute_draft_sha256(candidate)
                cdraft = _parse_draft_file(candidate, csha)
                if cdraft is None or isinstance(cdraft, dict):
                    continue
                ckey = str(cdraft.card_key).upper()
                ctime = candidate.stat().st_mtime
            except (OSError, UnparseableCardIdError, UnicodeError):
                continue
            previous = latest_meta.get(ckey)
            if previous is None or ctime > previous[0]:
                latest_meta[ckey] = (ctime, csha)
        latest_drafts = {k: v[1] for k, v in latest_meta.items()}

    for path in paths:
        if path.name.endswith(".card.md") or path.name.startswith("._"):
            continue
        sha = compute_draft_sha256(path)
        if sha in approved or sha in quarantined:
            continue
        try:
            draft = _parse_draft_file(path, sha)
        except UnparseableCardIdError as exc:
            quarantined[sha] = f"unparseable: {_mask_secret(str(exc))}"
            _save_quarantine(q_path, quarantined)
            quarantined_count += 1
            results.append({"workflow_id": sha, "task_queue": GATE_A_TASK_QUEUE, "status": "needs_refinement", "reason": str(exc)})
            continue
        if draft is None:
            continue

        ck = draft.get("card_key", "") if isinstance(draft, dict) else getattr(draft, "card_key", "")
        proj = ck.partition("-")[0].upper()
        configured_slugs = {
            str(meta.get("project", "")).upper()
            for meta in expected_owners.values()
            if isinstance(meta, dict) and meta.get("project")
        }
        # Gate A-only project prefixes do not change Kaneo assignment ownership.
        extra_projects = (cfg_data.get("gate_a") or {}).get("additional_projects") or []
        if configured_slugs and isinstance(extra_projects, (list, tuple)):
            configured_slugs.update(str(p).strip().upper() for p in extra_projects if str(p).strip())
        if configured_slugs and proj not in configured_slugs:
            reason = f"unknown_project:{proj}"
            logging.getLogger("gate_a_worker").warning("quarantining %s: %s", ck, _mask_secret(reason))
            quarantined[sha] = reason
            _save_quarantine(q_path, quarantined)
            quarantined_count += 1
            results.append({"workflow_id": sha, "card_key": ck, "status": "quarantined", "reason": reason})
            continue

        if reconcile:
            latest = latest_drafts.get(str(ck).upper())
            if latest is not None and latest != sha:
                results.append({"workflow_id": sha, "card_key": ck, "status": "superseded"})
                continue
            try:
                existing = await _existing_gate_a_decision(client, draft, sha, nonblocking=True)
            except Exception as exc:
                # Never quarantine a draft because Temporal or the debt store was temporarily unavailable.
                logging.getLogger("gate_a_worker").warning(
                    "Gate A reconciliation failed card=%s detail=%s", ck, _mask_secret(f"{type(exc).__name__}: {exc}")
                )
                results.append({"workflow_id": sha, "card_key": ck, "status": "reconcile_error"})
                continue
            if existing is not None:
                results.append({"workflow_id": sha, "card_key": ck, "status": existing})
                continue

        try:
            draft = _resolve_context_draft(draft, cfg_data)
        except (ValueError, OSError) as exc:
            reason = f"context_routing: {_mask_secret(str(exc))}"
            quarantined[sha] = reason
            _save_quarantine(q_path, quarantined)
            quarantined_count += 1
            results.append({"workflow_id": sha, "card_key": ck, "status": "needs_refinement", "reason": reason})
            continue

        inp = GateAChecklistInput(
            draft=draft,
            roles=roles,
            approvals_path=str(app_path),
            activity_timeout_s=activity_timeout_s,
            nonblocking=reconcile,
        )
        try:
            if wait:
                await client.execute_workflow(GateAAutomationWorkflow.run, inp, id=sha, task_queue=GATE_A_TASK_QUEUE)
                results.append({"workflow_id": sha, "card_key": ck, "status": "completed"})
            else:
                await client.start_workflow(GateAAutomationWorkflow.run, inp, id=sha, task_queue=GATE_A_TASK_QUEUE)
                results.append({"workflow_id": sha, "card_key": ck, "status": "started"})
        except WorkflowAlreadyStartedError:
            results.append({"workflow_id": sha, "card_key": ck, "status": "already_started"})
        except Exception as exc:
            reason = _mask_secret(f"{type(exc).__name__}: {exc}")
            if _is_transient_timeout_error(exc):
                logging.getLogger("gate_a_worker").warning("transient timeout for %s (not quarantining): %s", ck, reason)
                results.append({"workflow_id": sha, "card_key": ck, "status": "transient_timeout", "reason": reason})
                continue
            logging.getLogger("gate_a_worker").warning("quarantining %s: %s", ck, reason)
            quarantined[sha] = reason
            _save_quarantine(q_path, quarantined)
            quarantined_count += 1
            results.append({"workflow_id": sha, "card_key": ck, "status": "quarantined", "reason": reason})
    return {"results": results, "quarantined": quarantined_count}


async def watch_intake(
    client: Any,
    *,
    intake_dir: str | pathlib.Path,
    approvals_path: str | pathlib.Path,
    config_path: str | pathlib.Path,
    quarantine_path: str | pathlib.Path | None = None,
    kaneo_comment: Callable[[str, str], None] | None = None,
    writer_cmd: list[str] | None = None,
    poll_interval_s: float = 1.0,
    stop_event: asyncio.Event | None = None,
) -> None:
    """Start independent Gate A workflows for new or changed drafts and reconcile their Temporal results."""
    seen: dict[str, tuple[int, int]] = {}
    elapsed = 0.0
    reconcile_interval = min(GATE_A_RECONCILE_INTERVAL_S, GATE_A_SWEEP_INTERVAL_S)
    q_path = quarantine_path or default_quarantine_path(approvals_path)
    while stop_event is None or not stop_event.is_set():
        orders_dir = pathlib.Path(intake_dir)
        current = _intake_snapshot(orders_dir)
        changed = any(seen.get(name) != sig for name, sig in current.items())
        if changed or elapsed >= reconcile_interval:
            try:
                await process_intake_once(
                    client,
                    intake_dir=intake_dir,
                    approvals_path=approvals_path,
                    config_path=config_path,
                    quarantine_path=q_path,
                    kaneo_comment=kaneo_comment,
                    writer_cmd=writer_cmd,
                    wait=False,
                    reconcile=True,
                )
            except Exception as exc:
                logging.getLogger("gate_a_worker").error(
                    "Gate A intake scan failed: %s", _mask_secret(f"{type(exc).__name__}: {exc}")
                )
            seen = current
            elapsed = 0.0
        await asyncio.sleep(poll_interval_s)
        elapsed += poll_interval_s


async def _run_main() -> None:  # pragma: no cover
    env = _cfg_mod.gate_a_runtime_env()
    cfg_path = pathlib.Path(env["config_path"])
    cfg_data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    temporal_cfg = cfg_data.get("temporal") or {}
    target = str(temporal_cfg.get("target") or "127.0.0.1:7233")
    namespace = str(temporal_cfg.get("namespace") or "agentops")
    intake_dir = env["intake_dir"]
    approvals_path = env["approvals_path"]

    client = await Client.connect(target, namespace=namespace)
    worker = build_gate_a_worker(
        client,
        intake_dir=intake_dir,
        approvals_path=approvals_path,
        config_path=str(cfg_path),
    )
    set_gate_a_runtime_hooks(persist_verdicts=True)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_event.set)

    async with worker:
        watch_task = asyncio.create_task(
            watch_intake(
                client,
                intake_dir=intake_dir,
                approvals_path=approvals_path,
                config_path=str(cfg_path),
                stop_event=stop_event,
            )
        )
        await stop_event.wait()
        watch_task.cancel()
        try:
            await watch_task
        except asyncio.CancelledError:
            pass


if __name__ == "__main__":  # pragma: no cover
    install_redacting_hooks()
    asyncio.run(_run_main())
