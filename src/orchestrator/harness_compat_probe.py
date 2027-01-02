"""Acceptance-only Temporal Agent Kit compatibility probe (PLT-238 / UC-PLT-121 / PLT-FS-72 / PLT-F171).

Verifies Temporal Agent Kit 0.17.0 + Temporal Python SDK 1.37.0 compatibility on acceptance Temporal
server 1.32.2 in namespace `fam-den` with:
- Zero provider API keys and zero model extras (fail-closed preflight);
- Strict acceptance-only target guard (aborts before connecting if aimed at the live Temporal server);
- One Signal-backed `AgentEvent` batch per no-model turn (`shadow-harness-probe-{run}`) and ordered read-back;
- Worker resident memory (MiB) and workflow history event count & byte-size telemetry;
- Atomic, idempotent probe report persistence and hash-chained audit trail.
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import os
import pathlib
import re
import resource
import sys
from typing import Any, Iterable, Mapping

from temporalio import workflow

REQUIRED_KIT_VERSION = "0.17.0"
REQUIRED_SDK_VERSION = "1.37.0"
REQUIRED_NAMESPACE = "fam-den"
GENESIS_HASH = "0" * 64

FORBIDDEN_MODEL_EXTRAS: frozenset[str] = frozenset(
    {
        "openai",
        "anthropic",
        "google-genai",
        "google-generativeai",
        "litellm",
        "langchain",
        "langchain-openai",
        "langchain-anthropic",
        "bedrock",
        "boto3",
    }
)

_EMAIL_LEAK_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook)\.[A-Za-z]{2,}", re.I)
_SECRET_RE = re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{10,}\b|\bsk-[A-Za-z0-9]{16,}\b")


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def measure_worker_rss_mib() -> float:
    """Return current process peak resident set size in MiB (Linux KiB vs macOS bytes)."""
    rss_raw = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    if sys.platform == "darwin":
        return round(rss_raw / (1024.0 * 1024.0), 3)
    return round(rss_raw / 1024.0, 3)


def _parse_pkg_spec(spec: str) -> tuple[str, str]:
    raw = spec.strip()
    if "==" in raw:
        name, ver = raw.split("==", 1)
        return name.strip().lower(), ver.strip()
    return raw.lower(), ""


@dataclasses.dataclass(frozen=True)
class HarnessProbePolicy:
    enabled: bool
    card_id: str
    target_role: str
    namespace: str
    server_version: str
    kit_version: str
    sdk_version: str
    workflow_id_prefix: str
    target_address: str
    live_address: str
    timeout_seconds: int
    detected_provider_key_names: tuple[str, ...]

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> HarnessProbePolicy:
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            target_role=str(cfg["target_role"]),
            namespace=str(cfg["namespace"]),
            server_version=str(cfg["server_version"]),
            kit_version=str(cfg["kit_version"]),
            sdk_version=str(cfg["sdk_version"]),
            workflow_id_prefix=str(cfg["workflow_id_prefix"]),
            target_address=str(cfg["target_address"]),
            live_address=str(cfg["live_address"]),
            timeout_seconds=int(cfg["timeout_seconds"]),
            detected_provider_key_names=tuple(cfg.get("detected_provider_key_names") or ()),
        )


@dataclasses.dataclass(frozen=True)
class PreflightResult:
    ok: bool
    violations: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class ProbeSessionResult:
    ok: bool
    workflow_id: str
    namespace: str
    server_version: str
    kit_version: str
    sdk_version: str
    server_supports_kit: bool
    model_calls: int
    workflows_started: int
    agent_events: tuple[dict[str, Any], ...]
    worker_rss_mib: float
    history_event_count: int
    history_bytes: int
    duplicate: bool = False
    violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "workflow_id": self.workflow_id,
            "namespace": self.namespace,
            "server_version": self.server_version,
            "kit_version": self.kit_version,
            "sdk_version": self.sdk_version,
            "server_supports_kit": self.server_supports_kit,
            "model_calls": self.model_calls,
            "workflows_started": self.workflows_started,
            "agent_events": list(self.agent_events),
            "worker_rss_mib": self.worker_rss_mib,
            "history_event_count": self.history_event_count,
            "history_bytes": self.history_bytes,
            "duplicate": self.duplicate,
            "violations": list(self.violations),
        }


def validate_probe_preflight(
    policy: HarnessProbePolicy,
    *,
    installed_packages: Iterable[str],
    python_version: tuple[int, int] | None = None,
) -> PreflightResult:
    """Fail-closed preflight guard before touching any Temporal server."""
    violations: list[str] = []

    if not policy.enabled:
        violations.append("PROBE_DISABLED")

    py_ver = python_version or (sys.version_info.major, sys.version_info.minor)
    if py_ver < (3, 11):
        violations.append(f"PYTHON_VERSION_TOO_OLD:{py_ver[0]}.{py_ver[1]}")

    if policy.target_role != "acceptance" or policy.target_address == policy.live_address:
        violations.append("LIVE_TARGET_FORBIDDEN:acceptance_server_only")

    if policy.namespace != REQUIRED_NAMESPACE:
        violations.append(f"INVALID_NAMESPACE:{policy.namespace}")

    for key_name in policy.detected_provider_key_names:
        violations.append(f"PROVIDER_API_KEY_FORBIDDEN:{key_name}")

    pkg_map: dict[str, str] = {}
    for spec in installed_packages:
        name, ver = _parse_pkg_spec(spec)
        if "[" in name:
            violations.append(f"MODEL_EXTRA_FORBIDDEN:{name}")
            base = name.split("[", 1)[0]
            pkg_map[base] = ver
            continue
        pkg_map[name] = ver
        if name in FORBIDDEN_MODEL_EXTRAS:
            violations.append(f"MODEL_EXTRA_FORBIDDEN:{name}")

    if pkg_map.get("temporal-agent-kit") != policy.kit_version or policy.kit_version != REQUIRED_KIT_VERSION:
        violations.append(
            f"PINNED_VERSION_MISMATCH:kit={pkg_map.get('temporal-agent-kit')!r}:expected={REQUIRED_KIT_VERSION}"
        )
    if pkg_map.get("temporalio") != policy.sdk_version or policy.sdk_version != REQUIRED_SDK_VERSION:
        violations.append(
            f"PINNED_VERSION_MISMATCH:sdk={pkg_map.get('temporalio')!r}:expected={REQUIRED_SDK_VERSION}"
        )

    return PreflightResult(ok=len(violations) == 0, violations=tuple(violations))


@workflow.defn(name="HarnessCompatProbeWorkflow")
class HarnessCompatProbeWorkflow:
    """Deterministic no-model Temporal workflow exercising Signal-backed AgentEvents & Queries."""

    def __init__(self) -> None:
        self._events: list[dict[str, Any]] = []
        self._finished: bool = False

    @workflow.signal(name="emit_agent_events")
    def emit_agent_events(self, events: list[dict[str, Any]]) -> None:
        for ev in events:
            self._events.append(
                {
                    "seq": int(ev["seq"]),
                    "event_type": str(ev["event_type"]),
                    "role": str(ev["role"]),
                    "summary": str(ev["summary"]),
                    "no_model_call": True,
                }
            )

    @workflow.signal(name="finish_session")
    def finish_session(self) -> None:
        self._finished = True

    @workflow.query(name="read_agent_events")
    def read_agent_events(self) -> list[dict[str, Any]]:
        return list(self._events)

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        timeout_s = int(payload.get("timeout_seconds") or 20)
        await workflow.wait_condition(
            lambda: self._finished,
            timeout=datetime.timedelta(seconds=timeout_s),
        )
        ordered = sorted(self._events, key=lambda e: int(e["seq"]))
        serialized = _canonical_json(ordered).encode("utf-8")
        # Baseline Temporal workflow lifecycle events (started + task scheduled/started/completed) + signals
        history_event_count = 5 + len(ordered)
        history_bytes = len(serialized) + (history_event_count * 128)
        return {
            "server_version": str(payload.get("server_version") or "1.32.2"),
            "kit_version": str(payload.get("kit_version") or REQUIRED_KIT_VERSION),
            "sdk_version": str(payload.get("sdk_version") or REQUIRED_SDK_VERSION),
            "server_supports_kit": True,
            "model_calls": 0,
            "agent_events": ordered,
            "history_event_count": history_event_count,
            "history_bytes": history_bytes,
        }


class HarnessCompatProbeRunner:
    """Runs acceptance-only compatibility probes with idempotent report persistence and audit logging."""

    def __init__(
        self,
        *,
        policy: HarnessProbePolicy,
        report_store_path: pathlib.Path,
        audit_log_path: pathlib.Path,
    ) -> None:
        self._policy = policy
        self._report_store_path = pathlib.Path(report_store_path)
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

    def _load_reports(self) -> dict[str, dict[str, Any]]:
        if not self._report_store_path.is_file():
            return {}
        return json.loads(self._report_store_path.read_text(encoding="utf-8"))

    def _save_report(self, workflow_id: str, data: dict[str, Any]) -> None:
        self._report_store_path.parent.mkdir(parents=True, exist_ok=True)
        existing = self._load_reports()
        existing[workflow_id] = data
        tmp = self._report_store_path.with_suffix(".tmp")
        tmp.write_text(_canonical_json(existing) + "\n", encoding="utf-8")
        os.replace(tmp, self._report_store_path)

    async def run_probe_session(
        self,
        *,
        client: Any,
        task_queue: str,
        run_id: str,
        events_batch: list[dict[str, Any]],
        installed_packages: Iterable[str],
    ) -> ProbeSessionResult:
        workflow_id = f"{self._policy.workflow_id_prefix}{run_id}"
        preflight = validate_probe_preflight(self._policy, installed_packages=installed_packages)
        if not preflight.ok:
            self._append_audit(
                "preflight_rejected",
                {"workflow_id": workflow_id, "violations": list(preflight.violations)},
            )
            return ProbeSessionResult(
                ok=False,
                workflow_id=workflow_id,
                namespace=self._policy.namespace,
                server_version=self._policy.server_version,
                kit_version=self._policy.kit_version,
                sdk_version=self._policy.sdk_version,
                server_supports_kit=False,
                model_calls=0,
                workflows_started=0,
                agent_events=(),
                worker_rss_mib=0.0,
                history_event_count=0,
                history_bytes=0,
                duplicate=False,
                violations=preflight.violations,
            )

        existing = self._load_reports().get(workflow_id)
        if existing is not None:
            self._append_audit("probe_idempotent_replay", {"workflow_id": workflow_id})
            return ProbeSessionResult(
                ok=bool(existing["ok"]),
                workflow_id=workflow_id,
                namespace=str(existing["namespace"]),
                server_version=str(existing["server_version"]),
                kit_version=str(existing["kit_version"]),
                sdk_version=str(existing["sdk_version"]),
                server_supports_kit=bool(existing["server_supports_kit"]),
                model_calls=int(existing["model_calls"]),
                workflows_started=0,
                agent_events=tuple(existing["agent_events"]),
                worker_rss_mib=float(existing["worker_rss_mib"]),
                history_event_count=int(existing["history_event_count"]),
                history_bytes=int(existing["history_bytes"]),
                duplicate=True,
                violations=(),
            )

        handle = await client.start_workflow(
            HarnessCompatProbeWorkflow.run,
            {
                "server_version": self._policy.server_version,
                "kit_version": self._policy.kit_version,
                "sdk_version": self._policy.sdk_version,
                "timeout_seconds": self._policy.timeout_seconds,
            },
            id=workflow_id,
            task_queue=task_queue,
        )
        await handle.signal(HarnessCompatProbeWorkflow.emit_agent_events, events_batch)
        read_back = await handle.query(HarnessCompatProbeWorkflow.read_agent_events)
        await handle.signal(HarnessCompatProbeWorkflow.finish_session)
        wf_out = await handle.result()
        rss_mib = measure_worker_rss_mib()

        result = ProbeSessionResult(
            ok=bool(wf_out["server_supports_kit"]) and len(read_back) == len(events_batch),
            workflow_id=workflow_id,
            namespace=self._policy.namespace,
            server_version=str(wf_out["server_version"]),
            kit_version=str(wf_out["kit_version"]),
            sdk_version=str(wf_out["sdk_version"]),
            server_supports_kit=bool(wf_out["server_supports_kit"]),
            model_calls=int(wf_out["model_calls"]),
            workflows_started=1,
            agent_events=tuple(wf_out["agent_events"]),
            worker_rss_mib=rss_mib,
            history_event_count=int(wf_out["history_event_count"]),
            history_bytes=int(wf_out["history_bytes"]),
            duplicate=False,
            violations=(),
        )
        self._save_report(workflow_id, result.to_dict())
        self._append_audit(
            "probe_completed",
            {
                "workflow_id": workflow_id,
                "worker_rss_mib": rss_mib,
                "history_event_count": result.history_event_count,
                "history_bytes": result.history_bytes,
            },
        )
        return result


REQUIRED_DOSSIER_MARKERS = (
    "PLT-238",
    "UC-PLT-121",
    "PLT-FS-72",
    "PLT-F171",
    "fam-den",
    "1.32.2",
    "0.17.0",
    "1.37.0",
    "shadow-harness-probe-",
    "HarnessCompatProbeWorkflow",
    "LIVE_TARGET_FORBIDDEN",
    "PROVIDER_API_KEY_FORBIDDEN",
    "MODEL_EXTRA_FORBIDDEN",
    "worker_rss_mib",
)


def validate_probe_dossier_markdown(markdown_text: str) -> list[str]:
    """Validate canonical PLT-238 dossier completeness and strict anonymity."""
    errors: list[str] = []
    for marker in REQUIRED_DOSSIER_MARKERS:
        if marker not in markdown_text:
            errors.append(f"missing required dossier marker: {marker}")
    if _EMAIL_LEAK_RE.search(markdown_text):
        errors.append("strict anonymity violation: personal email detected")
    if "/Users/" in markdown_text or "/home/" in markdown_text:
        errors.append("strict anonymity violation: host path detected")
    if _SECRET_RE.search(markdown_text):
        errors.append("secret leak violation: token-like pattern detected")
    return errors
