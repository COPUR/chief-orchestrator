"""Reactive exception-handler agent: 15m Temporal schedule, windowed analyzer, durable registry,
family-repo GitHub App issue filer, pre-schedule/pre-provider guards, async heartbeat subprocess,
and Turkish daily summary (PLT-244 / UC-PLT-127 / PLT-FS-78 / PLT-F177).
"""

from __future__ import annotations

from datetime import timedelta
import hashlib
import json
import pathlib
import re
from typing import Any, Callable, Mapping

from temporalio import activity, workflow
from temporalio.common import SearchAttributeKey

with workflow.unsafe.imports_passed_through():
    import asyncio
    import os
    from temporalio.client import (
        Schedule,
        ScheduleActionStartWorkflow,
        ScheduleIntervalSpec,
        ScheduleOverlapPolicy,
        SchedulePolicy,
        ScheduleSpec,
        ScheduleState,
    )
    from . import config as _cfg_mod
    from .gate_a_automation import validate_card_key as _plt232_validate_card_key
    from .mask import mask as _mask_text

EXCEPTION_SEARCH_ATTRIBUTES: dict[str, str] = {
    "ExceptionSignature": "Keyword",
    "ExceptionClass": "Keyword",
    "IncidentIssue": "Keyword",
}

EXC_SIGNATURE_SA = SearchAttributeKey.for_keyword("ExceptionSignature")
EXC_CLASS_SA = SearchAttributeKey.for_keyword("ExceptionClass")
INCIDENT_ISSUE_SA = SearchAttributeKey.for_keyword("IncidentIssue")

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_ABS_PATH_RE = re.compile(r"(?:/[A-Za-z0-9_.-]+){2,}")
_HOST_PORT_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{2,5})?\b|\blocalhost:\d{2,5}\b")
_WF_ID_RE = re.compile(r"\b(?:wf|workflow_id|run)=[A-Za-z0-9_.:/-]+\b", re.I)
_HEX_RE = re.compile(r"\b[0-9a-f]{8,64}\b", re.I)
_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?Z?\b")
_NUM_RE = re.compile(r"\b\d+\b")

_TEST_QUEUE_PREFIXES = ("stub", "it-", "sweep-", "chief-acceptance-")


class PreScheduleValidationError(ValueError):
    """Raised when a card key fails pre-schedule validation before any workflow starts."""


def strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences from log/report text."""
    return _ANSI_RE.sub("", str(text or ""))


def anonymize_text(text: str) -> str:
    """Strip ANSI, paths, hosts, ports, workflow IDs, and secrets for customer-readable output."""
    s = strip_ansi(text)
    s = _WF_ID_RE.sub("<wf>", s)
    s = _HOST_PORT_RE.sub("<host>", s)
    s = _ABS_PATH_RE.sub("<path>", s)
    return _mask_text(s)


def normalize_message(message: str) -> str:
    """Normalize an error message into a stable fingerprintable string."""
    s = anonymize_text(message).lower()
    s = _TS_RE.sub("<ts>", s)
    s = _HEX_RE.sub("<hex>", s)
    s = _NUM_RE.sub("<n>", s)
    s = re.sub(r"\b(?:host|wf|workflow_id|run|port|path)=[a-z0-9_<>-]+", "", s)
    s = re.sub(r"<(?:wf|host|path|ts|hex|n)>", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def compute_signature(error_type: str, message: str, site: str = "") -> str:
    """Compute stable exception signature (error_type + normalized message + site)."""
    norm = normalize_message(message)
    et = str(error_type or "Error").strip()
    st = pathlib.Path(str(site or "")).name.strip()
    digest = hashlib.sha256(f"{et}|{norm}|{st}".encode("utf-8")).hexdigest()[:12]
    hint = re.sub(r"[^a-z0-9]+", "-", norm)[:24].strip("-") or "err"
    return f"{et.lower()}:{hint}:{digest}"


def classify_event(event: Mapping[str, Any]) -> str:
    """Classify an ingested failure event into transient, infra/resource, input/spec defect, test-pollution, or code defect."""
    tq = str(event.get("task_queue") or "").strip().lower()
    wf_id = str(event.get("workflow_id") or "").strip().lower()
    if any(tq.startswith(p) for p in _TEST_QUEUE_PREFIXES) or any(wf_id.startswith(p) for p in _TEST_QUEUE_PREFIXES):
        return "test-pollution"

    text = f"{event.get('error_type', '')} {strip_ansi(str(event.get('message', '')))}".lower()
    if any(k in text for k in ("retry-after", "429", "rate limit", "rate-limit", "temporarily unavailable", "timeout")):
        return "transient"
    if any(k in text for k in ("no space left on device", "disk full", "enospc", "connection refused", "oom", "cannot allocate memory")):
        return "infra/resource"
    if any(k in text for k in ("unparseablecardid", "invalid card", "missing card", "malformed draft", "input/spec")):
        return "input/spec defect"
    return "code defect"


class WatermarkStore:
    """Persisted watermark store guaranteeing strict idempotency per analyzed window."""

    def __init__(self, path: str | pathlib.Path) -> None:
        self.path = pathlib.Path(path)
        self._processed: set[str] = set()
        self._last_window: str = ""
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return
        if isinstance(data, dict):
            self._processed = {str(w) for w in (data.get("processed_windows") or []) if w}
            self._last_window = str(data.get("last_window") or "")

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps({"processed_windows": sorted(self._processed), "last_window": self._last_window}, indent=1, sort_keys=True),
            encoding="utf-8",
        )
        os.replace(tmp, self.path)

    def is_processed(self, window_id: str) -> bool:
        return str(window_id or "").strip() in self._processed

    def mark_processed(self, window_id: str) -> None:
        wid = str(window_id or "").strip()
        if wid:
            self._processed.add(wid)
            self._last_window = wid
            self._save()


class ErrorRegistry:
    """Durable JSON registry keyed by error signature."""

    def __init__(self, path: str | pathlib.Path) -> None:
        self.path = pathlib.Path(path)
        self._entries: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return
        if isinstance(data, dict):
            self._entries = {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._entries, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)

    def get(self, signature: str) -> dict[str, Any] | None:
        e = self._entries.get(signature)
        return dict(e) if e is not None else None

    def record(
        self,
        *,
        signature: str,
        error_class: str,
        family: str,
        ts: str,
        count: int = 1,
        issue_ref: str = "",
        remediation: str = "",
    ) -> dict[str, Any]:
        cur = self._entries.get(signature)
        if cur is None:
            cur = {
                "signature": signature,
                "count": int(count),
                "first_seen": ts,
                "last_seen": ts,
                "class": error_class,
                "owning_family": family.upper(),
                "issue_ref": issue_ref,
                "remediation": remediation,
                "status": "open",
            }
        else:
            cur["count"] = int(cur.get("count", 0)) + int(count)
            cur["last_seen"] = max(str(cur.get("last_seen", "")), ts) if ts else cur.get("last_seen", "")
            if issue_ref:
                cur["issue_ref"] = issue_ref
            if remediation:
                cur["remediation"] = remediation
            if cur.get("status") == "fixed":
                cur["regressed"] = True
        self._entries[signature] = cur
        self._save()
        return dict(cur)

    def set_status(self, signature: str, status: str, *, regression_test_id: str = "") -> dict[str, Any]:
        if signature not in self._entries:
            raise KeyError(f"unknown signature: {signature}")
        self._entries[signature]["status"] = status
        if regression_test_id:
            self._entries[signature]["regression_test_id"] = regression_test_id
        if status == "fixed":
            self._entries[signature]["regressed"] = False
        self._save()
        return dict(self._entries[signature])


def _format_issue_body(
    *,
    signature: str,
    error_class: str,
    family: str,
    count: int,
    first_seen: str,
    last_seen: str,
    sample_message: str,
    drafter_role: str,
) -> str:
    safe_msg = anonymize_text(sample_message)
    return (
        f"## Problem summary\n"
        f"Recurring `{error_class}` detected for family `{family}` (signature `{signature}`): {safe_msg}\n\n"
        f"## Evidence\n"
        f"- Total occurrences: {count}\n"
        f"- First seen: {first_seen}\n"
        f"- Last seen: {last_seen}\n\n"
        f"## Classification\n"
        f"- Class: `{error_class}`\n"
        f"- Owning family: `{family}`\n"
        f"- Drafted by role: `{drafter_role}`\n"
        f"- Governance: pending Engineering Lead approval (no order dispatched or merged; never sent directly to owner)\n\n"
        f"## Proposed fix\n"
        f"Add a failing regression test reproducing `{signature}`, implement the minimal preventive guard or fix, "
        f"and register the signature in the fixed-error regression manifest.\n\n"
        f"## Acceptance criteria\n"
        f"- Regression test reproduces `{signature}` red before the fix and passes green after.\n"
        f"- Coverage remains >= 85% bundle-wide and per module with zero skipped or weakened tests.\n"
    )


def analyze_window(
    *,
    window_id: str,
    events: list[Mapping[str, Any]],
    registry: ErrorRegistry,
    watermark: WatermarkStore,
    github_adapter: Any = None,
    family_repos: Mapping[str, str] | None = None,
    issue_label: str = "exception-proposal",
    drafter_role: str = "business-architect-drafter",
) -> dict[str, Any]:
    """Analyze one time window idempotently, update durable registry, and file/comment family-repo issues."""
    if watermark.is_processed(window_id):
        return {
            "window_id": window_id,
            "skipped_duplicate_window": True,
            "by_class": {},
            "issues_opened": 0,
            "issues_updated": 0,
            "owner_notifications": 0,
            "signatures": [],
        }

    repos = dict(family_repos or _cfg_mod.exception_handler_env()["family_repos"])
    by_class: dict[str, int] = {}
    clusters: dict[tuple[str, str, str], dict[str, Any]] = {}

    for ev in events:
        cls = classify_event(ev)
        by_class[cls] = by_class.get(cls, 0) + 1
        fam = str(ev.get("family") or "PLT").strip().upper()
        sig = compute_signature(str(ev.get("error_type") or "Error"), str(ev.get("message") or ""), str(ev.get("site") or ""))
        ts = str(ev.get("ts") or window_id)
        key = (fam, sig, cls)
        if key not in clusters:
            clusters[key] = {"family": fam, "signature": sig, "class": cls, "count": 0, "first_seen": ts, "last_seen": ts, "sample": str(ev.get("message") or "")}
        c = clusters[key]
        c["count"] += 1
        c["first_seen"] = min(c["first_seen"], ts)
        c["last_seen"] = max(c["last_seen"], ts)

    issues_opened = 0
    issues_updated = 0
    touched_sigs: list[dict[str, str]] = []

    for (fam, sig, cls), cl in clusters.items():
        entry = registry.record(signature=sig, error_class=cls, family=fam, ts=cl["last_seen"], count=cl["count"])
        issue_ref = str(entry.get("issue_ref") or "")
        if cls not in ("transient", "test-pollution") and github_adapter is not None:
            repo = repos.get(fam) or repos.get("PLT", "COPUR/chief-orchestrator")
            existing_ref = issue_ref or (github_adapter.find_open_issue(repo, sig) or "")
            if existing_ref:
                comment_body = anonymize_text(
                    f"Recurrence observed for `{sig}` (`{cls}`): total count={entry['count']}, "
                    f"last_seen={entry['last_seen']} (window {window_id})."
                )
                github_adapter.comment_issue(existing_ref, comment_body)
                registry.record(signature=sig, error_class=cls, family=fam, ts=cl["last_seen"], count=0, issue_ref=existing_ref)
                issue_ref = existing_ref
                issues_updated += 1
            else:
                body = _format_issue_body(
                    signature=sig,
                    error_class=cls,
                    family=fam,
                    count=int(entry["count"]),
                    first_seen=str(entry["first_seen"]),
                    last_seen=str(entry["last_seen"]),
                    sample_message=cl["sample"],
                    drafter_role=drafter_role,
                )
                labels = [issue_label, f"family:{fam}"]
                title = anonymize_text(f"[{fam}] Proposal ({cls}): {sig}")
                issue_ref = github_adapter.create_issue(repo, title, body, labels, sig)
                registry.record(signature=sig, error_class=cls, family=fam, ts=cl["last_seen"], count=0, issue_ref=issue_ref)
                issues_opened += 1
        touched_sigs.append({"signature": sig, "class": cls, "issue_ref": issue_ref})

    watermark.mark_processed(window_id)
    return {
        "window_id": window_id,
        "skipped_duplicate_window": False,
        "by_class": by_class,
        "issues_opened": issues_opened,
        "issues_updated": issues_updated,
        "owner_notifications": 0,
        "signatures": touched_sigs,
    }


def decide_rework_escalation(
    *,
    gate_failed: bool,
    input_spec_sound: bool,
    current_role: str,
    escalated_role: str | None = None,
) -> dict[str, Any]:
    """Tie rework escalation into exception handling: sound spec -> stronger role; spec defect -> refine first."""
    if not gate_failed:
        return {"action": "none", "next_role": current_role}
    if not input_spec_sound:
        return {"action": "refine_spec_first", "next_role": current_role}
    target_role = escalated_role or _cfg_mod.exception_handler_env()["escalated_role"]
    return {"action": "escalate_role", "next_role": target_role}


def mark_signature_fixed(
    registry: ErrorRegistry,
    manifest_path: str | pathlib.Path,
    *,
    signature: str,
    regression_test_id: str,
    test_passed: bool,
) -> dict[str, Any]:
    """Mark a signature fixed only when a green regression test reproduces it, adding it to the manifest."""
    if not test_passed or not str(regression_test_id or "").strip():
        raise ValueError("closing a signature as fixed requires a green regression test id")
    updated = registry.set_status(signature, "fixed", regression_test_id=regression_test_id)
    mp = pathlib.Path(manifest_path)
    mp.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(mp.read_text(encoding="utf-8")) if mp.is_file() else {}
    data[signature] = {"regression_test_id": regression_test_id, "status": "fixed"}
    mp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    return updated


def evaluate_fixed_error_gate(registry: ErrorRegistry, manifest_path: str | pathlib.Path) -> dict[str, Any]:
    """Return ok=False if any signature marked fixed in the regression manifest has recurred."""
    mp = pathlib.Path(manifest_path)
    if not mp.is_file():
        return {"ok": True, "regressed_signatures": []}
    manifest = json.loads(mp.read_text(encoding="utf-8"))
    regressed: list[str] = []
    for sig in sorted(manifest.keys()):
        entry = registry.get(sig)
        if entry and entry.get("regressed"):
            regressed.append(sig)
    return {"ok": len(regressed) == 0, "regressed_signatures": regressed}


def validate_card_key_pre_schedule(card_key: str) -> str:
    """Reuse PLT-232 validator pre-schedule to reject empty, *-0, *-TBD, and malformed keys."""
    raw = str(card_key or "").strip()
    if not raw or raw.upper().endswith("-0") or raw.upper().endswith("-TBD"):
        raise PreScheduleValidationError(f"invalid card key rejected pre-schedule: {raw!r}")
    try:
        return _plt232_validate_card_key(raw)
    except Exception as exc:
        raise PreScheduleValidationError(str(exc)) from exc


def run_with_pre_provider_card_check(
    *,
    card_key: str,
    card_exists: Callable[[str], bool],
    provider_fn: Callable[[], Any],
) -> dict[str, Any]:
    """Verify target card exists BEFORE launching any provider call; quarantine missing cards at attempt 1 with 0 model calls."""
    valid_key = validate_card_key_pre_schedule(card_key)
    if not card_exists(valid_key):
        return {"status": "quarantined", "card_key": valid_key, "attempts": 1, "model_calls": 0, "reason": "target_card_not_found"}
    result = provider_fn()
    return {"status": "ok", "card_key": valid_key, "attempts": 1, "model_calls": 1, "result": result}


async def run_subprocess_with_heartbeat(
    cmd: list[str],
    *,
    timeout_s: float = 60.0,
    heartbeat_interval_s: float = 5.0,
    heartbeat_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run an async subprocess with periodic heartbeats and clean child termination on timeout or cancellation."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    hb = heartbeat_fn or (lambda _msg: None)
    stop_evt = asyncio.Event()

    async def _beater() -> None:
        while not stop_evt.is_set():
            hb("subprocess_running")
            try:
                await asyncio.wait_for(stop_evt.wait(), timeout=heartbeat_interval_s)
            except asyncio.TimeoutError:
                pass

    beat_task = asyncio.create_task(_beater())
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        return {
            "returncode": int(proc.returncode or 0),
            "stdout": stdout_b.decode("utf-8", errors="replace"),
            "stderr": stderr_b.decode("utf-8", errors="replace"),
        }
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        if isinstance(exc, asyncio.TimeoutError):
            raise TimeoutError(f"subprocess timed out after {timeout_s}s") from None
        raise
    finally:
        stop_evt.set()
        await beat_task


def render_turkish_daily_summary(report: Mapping[str, Any]) -> str:
    """Render concise anonymised Turkish daily summary of exception counts and issues opened/updated."""
    by_cls = report.get("by_class") or {}
    parts = [f"{k}: {v}" for k, v in sorted(by_cls.items())]
    cls_txt = ", ".join(parts) if parts else "kayıt yok"
    opened = int(report.get("issues_opened") or 0)
    updated = int(report.get("issues_updated") or 0)
    return anonymize_text(
        f"Günlük İstisna Özeti — Sınıflar ({cls_txt}); açılan öneri: {opened}, güncellenen: {updated}."
    )


def render_status_report_hygiene(
    *,
    journal_lines: list[str],
    active_processes: list[Mapping[str, Any]],
) -> str:
    """Strip ANSI, group WARN/ERROR lines in human-readable Turkish, and render Gate A as 'Gate A kontrolü'."""
    active_labels: list[str] = []
    for p in active_processes:
        role = str(p.get("role") or "").lower()
        name = str(p.get("name") or "")
        if "gate_a" in role or "gate-a" in name.lower():
            active_labels.append("Gate A kontrolü")
        elif name:
            active_labels.append(anonymize_text(name))

    warn_count = 0
    err_count = 0
    for line in journal_lines:
        clean = strip_ansi(line)
        if "ERROR" in clean.upper():
            err_count += 1
        elif "WARN" in clean.upper():
            warn_count += 1

    active_txt = ", ".join(active_labels) if active_labels else "yok"
    return f"Şu an çalışan: {active_txt}\nSorunlar: {err_count} hata, {warn_count} uyarı."


async def reconcile_exception_handler_resources(
    admin_client: Any,
    *,
    env_cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Register Temporal search attributes BEFORE creating the 15m SKIP Temporal Schedule."""
    cfg = dict(env_cfg) if env_cfg is not None else _cfg_mod.exception_handler_env()
    ns = str(cfg["namespace"])
    sid = str(cfg["schedule_id"])
    interval_s = int(cfg["interval_s"])
    overlap = str(cfg["overlap_policy"]).upper()

    await admin_client.register_search_attributes(ns, dict(EXCEPTION_SEARCH_ATTRIBUTES))
    sched = Schedule(
        action=ScheduleActionStartWorkflow(
            ExceptionHandlerWorkflow.run,
            {"namespace": ns},
            id=f"exception-handler-tick-{sid}",
            task_queue="chief-plt",
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(seconds=interval_s))]),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
        state=ScheduleState(paused=False),
    )
    await admin_client.create_schedule(sid, sched)
    return {
        "namespace": ns,
        "schedule_id": sid,
        "interval_s": interval_s,
        "overlap_policy": overlap,
        "search_attributes": dict(EXCEPTION_SEARCH_ATTRIBUTES),
    }


@activity.defn(name="exception_handler_analyze_tick")
def exception_handler_analyze_tick(payload: dict[str, Any]) -> dict[str, Any]:
    env_cfg = _cfg_mod.exception_handler_env()
    state_dir = pathlib.Path(env_cfg["state_dir"])
    reg = ErrorRegistry(state_dir / "error-registry.json")
    wm = WatermarkStore(state_dir / "watermark.json")
    return analyze_window(
        window_id=str(payload.get("window_id") or "default"),
        events=list(payload.get("events") or []),
        registry=reg,
        watermark=wm,
        family_repos=env_cfg["family_repos"],
        issue_label=env_cfg["issue_label"],
        drafter_role=env_cfg["drafter_role"],
    )


@workflow.defn(name="ExceptionHandlerWorkflow")
class ExceptionHandlerWorkflow:
    """Reactive 15-minute exception-handler workflow updating durable search attributes."""

    @workflow.run
    async def run(self, cfg: dict[str, Any]) -> dict[str, Any]:
        res = await workflow.execute_activity(
            "exception_handler_analyze_tick",
            cfg,
            start_to_close_timeout=timedelta(minutes=5),
        )
        sigs = res.get("signatures") or []
        if sigs:
            top = sigs[0]
            workflow.upsert_search_attributes(
                [
                    EXC_SIGNATURE_SA.value_set(str(top.get("signature") or "none")),
                    EXC_CLASS_SA.value_set(str(top.get("class") or "none")),
                    INCIDENT_ISSUE_SA.value_set(str(top.get("issue_ref") or "none")),
                ]
            )
        return res
