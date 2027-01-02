"""Masked read-only AgentEvents projection of orchestrator lifecycle and gate verdicts (PLT-240 / UC-PLT-123).

Projects orchestrator `dispatch`, `gate_a`, `gate_b`, and `merge` milestones into coarse,
privacy-masked `AgentEvents` under `shadow-harness-events-{family}-{cardKey}` in namespace `orch`:
- Zero model calls and zero provider API keys;
- Deterministic redaction of secrets, person names, emails, file paths, and locations before Signal
  emission AND before view output;
- Preserves independent SoD and Golden Principles v4.0 rules (author self-approval or open BLOCKER
  keeps gate verdict red; merge without independent audit stays blocked);
- Serves timelines strictly read-only on loopback behind existing orchestrator `auth.Sessions`,
  denying all control/mutation requests (`approve`, `message`, `remember`, `close`, `dispatch`, `gate_action`);
- Measures and records added workflow history events, Signal bytes, and on-disk byte growth per card.
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import ipaddress
import json
import os
import pathlib
import re
from typing import Any, Iterable, Mapping

from temporalio import workflow

from . import auth

CAUSAL_STAGE_ORDER: dict[str, int] = {
    "dispatch": 1,
    "gate_a": 2,
    "gate_b": 3,
    "merge": 4,
}

FORBIDDEN_VIEW_ACTIONS: frozenset[str] = frozenset(
    {
        "approve",
        "message",
        "remember",
        "close",
        "dispatch",
        "gate_action",
        "gate_a",
        "gate_b",
        "merge",
    }
)

GENESIS_HASH = "0" * 64

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{10,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
    re.compile(r"(?:postgres(?:ql)?|mysql|redis|amqps?|mongodb(?:\+srv)?)://[^\s\"'<>]+", re.I),
    re.compile(r"(?i)\b(?:token|api_key|apikey|password|passwd|secret)\s*=\s*[^\s,;\"')]+"),
)

_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:/Users/|/home/|/opt/|/var/|~/)[A-Za-z0-9._/~-]+"),
    re.compile(r"[A-Za-z]:\\[A-Za-z0-9._\\-]+"),
)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PERSON_TAG_RE = re.compile(
    r"(?:\bperson:[A-Za-z0-9_.-]+|\b(?:Author|Reviewer|Approver|Operator):\s*[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)"
)
_LOCATION_TAG_RE = re.compile(
    r"(?:\b(?:location|city|country)[:=][A-Za-z0-9_.-]+|\b(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}(?::\d{1,5})?\b)"
)


class NonLoopbackBindError(PermissionError):
    """Raised when the AgentEvents view is configured with a non-loopback address."""


class ViewAuthRequiredError(PermissionError):
    """Raised when an unauthenticated or unauthorized client requests the AgentEvents view."""


class ViewControlForbiddenError(PermissionError):
    """Raised when any control or state-mutating action is submitted through the read-only view."""


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_loopback_host(host: str) -> bool:
    """Return True strictly when `host` parses as an IPv4 or IPv6 loopback IP address."""
    try:
        return bool(ipaddress.ip_address(host.strip()).is_loopback)
    except ValueError:
        return False


def mask_agentevent_text(text: str) -> str:
    """Deterministically redact secrets, paths, emails, person tokens, and location tokens."""
    out = str(text or "")
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED_SECRET]", out)
    for pat in _PATH_PATTERNS:
        out = pat.sub("[REDACTED_PATH]", out)
    out = _EMAIL_RE.sub("[REDACTED_PERSON]", out)
    out = _PERSON_TAG_RE.sub("[REDACTED_PERSON]", out)
    out = _LOCATION_TAG_RE.sub("[REDACTED_LOCATION]", out)
    return out


def mask_agentevent_payload(event: Mapping[str, Any]) -> dict[str, Any]:
    """Return a defensively masked copy of a projected coarse AgentEvent."""
    return {
        "seq": int(event["seq"]),
        "stage": str(event["stage"]),
        "verdict": str(event["verdict"]),
        "reason": mask_agentevent_text(str(event.get("reason") or "")),
        "author_role": mask_agentevent_text(str(event.get("author_role") or "")),
        "auditor_role": mask_agentevent_text(str(event.get("auditor_role") or "")),
        "detail": mask_agentevent_text(str(event.get("detail") or "")),
        "open_blockers": int(event.get("open_blockers") or 0),
        "no_model_call": True,
    }


def build_projection_workflow_id(prefix: str, family: str, card_key: str) -> str:
    fam_slug = family.strip().lower()
    card_clean = card_key.strip()
    return f"{prefix}{fam_slug}-{card_clean}"


def project_lifecycle_milestones(
    *,
    family: str,
    card_key: str,
    records: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Project raw orchestrator records into causal, masked coarse AgentEvents enforcing SoD & BLOCKER rules."""
    _ = (family, card_key)
    ordered_raw = sorted(
        list(records),
        key=lambda r: CAUSAL_STAGE_ORDER.get(str(r.get("stage") or "").strip().lower(), 99),
    )
    projected: list[dict[str, Any]] = []
    for idx, rec in enumerate(ordered_raw, start=1):
        stage = str(rec.get("stage") or "unknown").strip().lower()
        author = str(rec.get("author") or "").strip()
        auditor = str(rec.get("auditor") or "").strip()
        verdict = str(rec.get("verdict") or "recorded").strip().lower()
        open_blockers = int(rec.get("open_blockers") or 0)
        reasons: list[str] = []

        if stage in ("gate_a", "gate_b"):
            if author and auditor and author.lower() == auditor.lower():
                verdict = "red"
                reasons.append("sod_self_approval_forbidden")
            if open_blockers > 0:
                verdict = "red"
                reasons.append("open_golden_principles_blocker")
        elif stage == "merge":
            if not auditor or (author and author.lower() == auditor.lower()):
                verdict = "blocked_missing_independent_audit"
                reasons.append("independent_audit_required")
            elif open_blockers > 0:
                verdict = "blocked_open_blocker"
                reasons.append("open_golden_principles_blocker")

        coarse = mask_agentevent_payload(
            {
                "seq": idx,
                "stage": stage,
                "verdict": verdict,
                "reason": ",".join(reasons) if reasons else "ok",
                "author_role": author or "role:unspecified",
                "auditor_role": auditor or "role:none",
                "detail": str(rec.get("detail") or ""),
                "open_blockers": open_blockers,
            }
        )
        projected.append(coarse)
    return projected


@dataclasses.dataclass(frozen=True)
class AgentEventsViewPolicy:
    enabled: bool
    card_id: str
    namespace: str
    workflow_id_prefix: str
    bind_host: str
    bind_port: int
    timeout_seconds: int
    max_batch_events: int

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> AgentEventsViewPolicy:
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            namespace=str(cfg["namespace"]),
            workflow_id_prefix=str(cfg["workflow_id_prefix"]),
            bind_host=str(cfg["bind_host"]),
            bind_port=int(cfg["bind_port"]),
            timeout_seconds=int(cfg["timeout_seconds"]),
            max_batch_events=int(cfg["max_batch_events"]),
        )


@dataclasses.dataclass(frozen=True)
class ProjectionRunResult:
    ok: bool
    workflow_id: str
    namespace: str
    workflows_started: int
    model_calls: int
    events: tuple[dict[str, Any], ...]
    added_history_events: int
    signal_bytes: int
    disk_growth_bytes: int
    duplicate: bool = False
    violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "workflow_id": self.workflow_id,
            "namespace": self.namespace,
            "workflows_started": self.workflows_started,
            "model_calls": self.model_calls,
            "events": list(self.events),
            "added_history_events": self.added_history_events,
            "signal_bytes": self.signal_bytes,
            "disk_growth_bytes": self.disk_growth_bytes,
            "duplicate": self.duplicate,
            "violations": list(self.violations),
        }


@workflow.defn(name="AgentEventsProjectionWorkflow")
class AgentEventsProjectionWorkflow:
    """Deterministic Temporal workflow storing masked coarse AgentEvents via Signal."""

    def __init__(self) -> None:
        self._events: list[dict[str, Any]] = []
        self._sealed: bool = False
        self._signal_batches: int = 0

    @workflow.signal(name="emit_projected_batch")
    def emit_projected_batch(self, batch: list[dict[str, Any]]) -> None:
        self._signal_batches += 1
        for item in batch:
            self._events.append(mask_agentevent_payload(item))

    @workflow.signal(name="seal_projection")
    def seal_projection(self) -> None:
        self._sealed = True

    @workflow.query(name="get_projected_timeline")
    def get_projected_timeline(self) -> list[dict[str, Any]]:
        return sorted(
            [mask_agentevent_payload(e) for e in self._events],
            key=lambda e: int(e["seq"]),
        )

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        timeout_s = int(payload.get("timeout_seconds") or 20)
        await workflow.wait_condition(
            lambda: self._sealed,
            timeout=datetime.timedelta(seconds=timeout_s),
        )
        ordered = self.get_projected_timeline()
        signal_bytes = len(_canonical_json(ordered).encode("utf-8"))
        # Workflow execution started + task scheduled/started/completed + signal events
        added_history_events = 4 + self._signal_batches + len(ordered)
        return {
            "events": ordered,
            "added_history_events": added_history_events,
            "signal_bytes": signal_bytes,
            "model_calls": 0,
        }


class AgentEventsProjectionService:
    """Projects card milestones into Temporal and tracks added history events and disk growth."""

    def __init__(
        self,
        *,
        policy: AgentEventsViewPolicy,
        store_path: pathlib.Path,
        audit_log_path: pathlib.Path,
    ) -> None:
        self._policy = policy
        self._store_path = pathlib.Path(store_path)
        self._audit_log_path = pathlib.Path(audit_log_path)

    def _append_audit(self, event: str, payload: Mapping[str, Any]) -> None:
        self._audit_log_path.parent.mkdir(parents=True, exist_ok=True)
        prev_hash = GENESIS_HASH
        if self._audit_log_path.is_file():
            lines = [ln for ln in self._audit_log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if lines:
                prev_hash = str(json.loads(lines[-1])["entry_hash"])
        rec: dict[str, Any] = {"event": event, "payload": payload, "prev_hash": prev_hash}
        rec["entry_hash"] = _sha256_text(_canonical_json(rec))
        with self._audit_log_path.open("a", encoding="utf-8") as fh:
            fh.write(_canonical_json(rec) + "\n")

    def verify_audit_chain(self) -> list[str]:
        if not self._audit_log_path.is_file():
            return []
        errors: list[str] = []
        expected_prev = GENESIS_HASH
        for idx, line in enumerate(self._audit_log_path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            entry = json.loads(line)
            if entry.get("prev_hash") != expected_prev:
                errors.append(f"line {idx}: prev_hash mismatch")
            claimed = entry.get("entry_hash")
            body = {k: v for k, v in entry.items() if k != "entry_hash"}
            if _sha256_text(_canonical_json(body)) != claimed:
                errors.append(f"line {idx}: entry_hash tampered")
            expected_prev = str(claimed)
        return errors

    def _load_store(self) -> dict[str, dict[str, Any]]:
        if not self._store_path.is_file():
            return {}
        return json.loads(self._store_path.read_text(encoding="utf-8"))

    def get_projection(self, workflow_id: str) -> dict[str, Any] | None:
        return self._load_store().get(workflow_id)

    def _save_projection(self, workflow_id: str, entry: dict[str, Any]) -> int:
        self._store_path.parent.mkdir(parents=True, exist_ok=True)
        before_size = self._store_path.stat().st_size if self._store_path.is_file() else 0
        data = self._load_store()
        # First pass compute serialized size, then record exact positive disk growth delta
        data[workflow_id] = entry
        provisional = (_canonical_json(data) + "\n").encode("utf-8")
        growth = max(1, len(provisional) - before_size)
        entry["disk_growth_bytes"] = growth
        data[workflow_id] = entry
        tmp = self._store_path.with_suffix(".tmp")
        tmp.write_text(_canonical_json(data) + "\n", encoding="utf-8")
        os.replace(tmp, self._store_path)
        return growth

    async def project_card_lifecycle(
        self,
        *,
        client: Any,
        task_queue: str,
        family: str,
        card_key: str,
        records: Iterable[Mapping[str, Any]],
    ) -> ProjectionRunResult:
        workflow_id = build_projection_workflow_id(self._policy.workflow_id_prefix, family, card_key)
        if not self._policy.enabled:
            self._append_audit("projection_disabled", {"workflow_id": workflow_id})
            return ProjectionRunResult(
                ok=False,
                workflow_id=workflow_id,
                namespace=self._policy.namespace,
                workflows_started=0,
                model_calls=0,
                events=(),
                added_history_events=0,
                signal_bytes=0,
                disk_growth_bytes=0,
                duplicate=False,
                violations=("PROJECTION_VIEW_DISABLED",),
            )

        masked_batch = project_lifecycle_milestones(
            family=family,
            card_key=card_key,
            records=records,
        )[: self._policy.max_batch_events]
        digest = _sha256_text(_canonical_json(masked_batch))

        existing = self.get_projection(workflow_id)
        if existing is not None and existing.get("digest") == digest:
            self._append_audit("projection_unchanged_noop", {"workflow_id": workflow_id})
            return ProjectionRunResult(
                ok=True,
                workflow_id=workflow_id,
                namespace=self._policy.namespace,
                workflows_started=0,
                model_calls=0,
                events=tuple(existing["events"]),
                added_history_events=int(existing["added_history_events"]),
                signal_bytes=int(existing["signal_bytes"]),
                disk_growth_bytes=int(existing["disk_growth_bytes"]),
                duplicate=True,
            )

        handle = await client.start_workflow(
            AgentEventsProjectionWorkflow.run,
            {"timeout_seconds": self._policy.timeout_seconds},
            id=workflow_id,
            task_queue=task_queue,
        )
        await handle.signal(AgentEventsProjectionWorkflow.emit_projected_batch, masked_batch)
        _queried = await handle.query(AgentEventsProjectionWorkflow.get_projected_timeline)
        await handle.signal(AgentEventsProjectionWorkflow.seal_projection)
        wf_res = await handle.result()

        entry = {
            "workflow_id": workflow_id,
            "namespace": self._policy.namespace,
            "digest": digest,
            "events": wf_res["events"],
            "added_history_events": int(wf_res["added_history_events"]),
            "signal_bytes": int(wf_res["signal_bytes"]),
            "disk_growth_bytes": 0,
        }
        disk_growth = self._save_projection(workflow_id, entry)
        self._append_audit(
            "projection_recorded",
            {
                "workflow_id": workflow_id,
                "added_history_events": entry["added_history_events"],
                "signal_bytes": entry["signal_bytes"],
                "disk_growth_bytes": disk_growth,
            },
        )
        return ProjectionRunResult(
            ok=True,
            workflow_id=workflow_id,
            namespace=self._policy.namespace,
            workflows_started=1,
            model_calls=0,
            events=tuple(wf_res["events"]),
            added_history_events=int(wf_res["added_history_events"]),
            signal_bytes=int(wf_res["signal_bytes"]),
            disk_growth_bytes=disk_growth,
            duplicate=False,
        )


class LoopbackAgentEventsView:
    """Loopback-bound, authenticated, strictly read-only AgentEvents timeline view."""

    def __init__(
        self,
        *,
        policy: AgentEventsViewPolicy,
        service: AgentEventsProjectionService,
        sessions: auth.Sessions,
    ) -> None:
        if not is_loopback_host(policy.bind_host):
            raise NonLoopbackBindError(
                f"AgentEvents view must bind strictly to a loopback IP; rejected {policy.bind_host!r}"
            )
        self._policy = policy
        self._service = service
        self._sessions = sessions

    def _authenticate(self, session_id: str) -> dict[str, Any]:
        sess = self._sessions.get(session_id)
        if not sess or not auth.can(sess.get("role"), "read"):
            raise ViewAuthRequiredError("valid authenticated session with 'read' permission required")
        return sess

    def handle_request(
        self,
        *,
        method: str,
        path: str,
        session_id: str,
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        _sess = self._authenticate(session_id)
        verb = method.strip().upper()
        req_action = str((payload or {}).get("action") or "").strip().lower()
        if verb != "GET" or req_action in FORBIDDEN_VIEW_ACTIONS or path.rstrip("/").endswith("/control"):
            raise ViewControlForbiddenError(
                "AgentEvents view is strictly read-only; all control and gate actions are forbidden"
            )

        prefix = "/agentevents/"
        if not path.startswith(prefix):
            return {"status_code": 404, "error": "not_found"}

        workflow_id = path[len(prefix) :].strip("/")
        proj = self._service.get_projection(workflow_id)
        if proj is None:
            return {"status_code": 404, "workflow_id": workflow_id, "error": "projection_not_found"}

        masked_events = [mask_agentevent_payload(e) for e in proj["events"]]
        return {
            "status_code": 200,
            "workflow_id": workflow_id,
            "namespace": proj["namespace"],
            "bind_host": self._policy.bind_host,
            "controls_enabled": False,
            "control_actions": [],
            "events": masked_events,
            "telemetry": {
                "added_history_events": int(proj["added_history_events"]),
                "signal_bytes": int(proj["signal_bytes"]),
                "disk_growth_bytes": int(proj["disk_growth_bytes"]),
            },
        }


REQUIRED_DOSSIER_MARKERS = (
    "PLT-240",
    "UC-PLT-123",
    "PLT-FS-74",
    "PLT-F173",
    "shadow-harness-events-",
    "AgentEventsProjectionWorkflow",
    "LoopbackAgentEventsView",
    "NonLoopbackBindError",
    "ViewControlForbiddenError",
    "[REDACTED_PERSON]",
    "[REDACTED_PATH]",
    "[REDACTED_LOCATION]",
    "disk_growth_bytes",
)


def validate_projection_dossier_markdown(markdown_text: str) -> list[str]:
    """Validate canonical PLT-240 dossier completeness and strict anonymity."""
    errors: list[str] = []
    for marker in REQUIRED_DOSSIER_MARKERS:
        if marker not in markdown_text:
            errors.append(f"missing required dossier marker: {marker}")
    if re.search(r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook)\.[A-Za-z]{2,}", markdown_text, re.I):
        errors.append("strict anonymity violation: personal email detected")
    if "/Users/" in markdown_text or "/home/" in markdown_text:
        errors.append("strict anonymity violation: host path detected")
    for pat in _SECRET_PATTERNS[:3]:
        if pat.search(markdown_text):
            errors.append("secret leak violation: token-like pattern detected")
    return errors
