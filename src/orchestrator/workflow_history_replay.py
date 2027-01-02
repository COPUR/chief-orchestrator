"""Replay tests against recorded Temporal histories in CI (PLT-213 / UC-PLT-97 / PLT-FS-48 / PLT-F142).

Provides:
1. Deterministic history-capture harness (`capture_workflow_history_fixture`) against an isolated,
   ephemeral test Temporal server (`WorkflowEnvironment.start_time_skipping()`, never a live server),
   tagging each fixture with `workflow_name`, `version_tag`, `namespace`, and `active_patches`;
2. Recursive payload & host-identity scrubber (`scrub_history_dict`) and pre-commit / pre-replay
   secret-hygiene validator (`validate_history_fixture_hygiene`) inspecting both plain JSON strings
   and base64-encoded Temporal `Payload.data` blobs;
3. Purely in-memory offline CI replay suite (`replay_history_corpus`, `replay_committed_default_corpus`)
   using `temporalio.worker.Replayer` and `WorkflowHistory.from_json` under bounded timeouts, reporting
   `workflow_name`, `version_tag`, and mismatched `event_id` on any `NondeterminismError`;
4. Retention-safe history refresh (`refresh_history_corpus`) that appends new `workflow.patched`
   versions alongside older fixtures and refuses to delete or overwrite fixtures whose version still
   has open runs in the family namespace;
5. Temporal assurance workflow (`HistoryReplayAssuranceWorkflow`) and hash-chained audit verification.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import datetime
import hashlib
import json
import pathlib
import re
import uuid
from typing import Any, Callable, Iterable, Mapping

from temporalio import activity, workflow
from temporalio.client import WorkflowHistory
from temporalio.common import RetryPolicy
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker

GENESIS_HASH = "0" * 64
ANONYMIZED_WORKER_IDENTITY = "0@anonymized-worker"
EMAIL_LEAK_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook)\.[A-Za-z]{2,}", re.I)
HOST_IDENTITY_LEAK_RE = re.compile(r"\b\d+@(?!anonymized-worker\b)[A-Za-z0-9._-]+")
SCHEDULED_EVENT_NAME_RE = re.compile(r"scheduled event '([^']+)'")

SENSITIVE_KEY_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "token",
        "access_token",
        "refresh_token",
        "secret",
        "client_secret",
        "password",
        "passwd",
        "credential",
        "authorization",
        "private_key",
    }
)

SECRET_PATTERNS = (
    re.compile(r"(?:postgres(?:ql)?|mysql|redis|amqps?|mongodb(?:\+srv)?)://[^\s\"'<>]+", re.I),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{10,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{10,}"),
)


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _mask_string(val: str) -> str:
    masked = val
    for pat in SECRET_PATTERNS:
        masked = pat.sub("[REDACTED]", masked)
    masked = EMAIL_LEAK_RE.sub("[REDACTED-EMAIL]", masked)
    if "/Users/" in masked or "/home/" in masked:
        masked = re.sub(r"/(?:Users|home)/[^\s\"'<>]+", "[REDACTED-PATH]", masked)
    return masked


def _scrub_decoded_payload_value(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if str(k).strip().lower() in SENSITIVE_KEY_NAMES:
                out[k] = "[REDACTED]"
            else:
                out[k] = _scrub_decoded_payload_value(v)
        return out
    if isinstance(obj, list):
        return [_scrub_decoded_payload_value(x) for x in obj]
    if isinstance(obj, str):
        return _mask_string(obj)
    return obj


def _scrub_payload_entry(payload_entry: dict[str, Any]) -> dict[str, Any]:
    copied = dict(payload_entry)
    b64_data = copied.get("data")
    if isinstance(b64_data, str) and b64_data:
        try:
            raw_bytes = base64.b64decode(b64_data)
            parsed = json.loads(raw_bytes.decode("utf-8"))
            scrubbed = _scrub_decoded_payload_value(parsed)
            encoded = json.dumps(scrubbed, sort_keys=True, separators=(",", ":")).encode("utf-8")
            copied["data"] = base64.b64encode(encoded).decode("ascii")
        except Exception:
            try:
                txt = base64.b64decode(b64_data).decode("utf-8")
                copied["data"] = base64.b64encode(_mask_string(txt).encode("utf-8")).decode("ascii")
            except Exception:
                pass
    return copied


def scrub_history_dict(node: Any) -> Any:
    """Recursively mask sensitive payload fields, tokens, paths, and worker host identities."""
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k == "identity" and isinstance(v, str):
                out[k] = ANONYMIZED_WORKER_IDENTITY
            elif k == "payloads" and isinstance(v, list):
                out[k] = [_scrub_payload_entry(p) if isinstance(p, dict) else scrub_history_dict(p) for p in v]
            else:
                out[k] = scrub_history_dict(v)
        return out
    if isinstance(node, list):
        return [scrub_history_dict(item) for item in node]
    if isinstance(node, str):
        return _mask_string(node)
    return node


def _find_hygiene_errors_in_text(text: str, location: str) -> list[str]:
    errs: list[str] = []
    for pat in SECRET_PATTERNS:
        if pat.search(text):
            errs.append(f"SECRET_HYGIENE_VIOLATION:{location}")
            break
    if EMAIL_LEAK_RE.search(text):
        errs.append(f"SECRET_HYGIENE_VIOLATION_EMAIL:{location}")
    if "/Users/" in text or "/home/" in text:
        errs.append(f"SECRET_HYGIENE_VIOLATION_HOST_PATH:{location}")
    if HOST_IDENTITY_LEAK_RE.search(text):
        errs.append(f"SECRET_HYGIENE_VIOLATION_WORKER_HOST:{location}")
    return errs


def validate_history_fixture_hygiene(fixture: Mapping[str, Any]) -> list[str]:
    """Fail-closed secret and host-detail hygiene check across plain JSON and base64 payloads."""
    errors: list[str] = []
    for req_field in ("fixture_id", "workflow_name", "version_tag", "workflow_id", "history"):
        if req_field not in fixture:
            errors.append(f"FIXTURE_MISSING_FIELD:{req_field}")
    if errors:
        return errors

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                sub = f"{path}.{k}"
                if k == "payloads" and isinstance(v, list):
                    for idx, p in enumerate(v):
                        if isinstance(p, dict) and isinstance(p.get("data"), str):
                            try:
                                decoded = base64.b64decode(p["data"]).decode("utf-8", errors="replace")
                                errors.extend(_find_hygiene_errors_in_text(decoded, f"{sub}[{idx}].data"))
                            except Exception:
                                errors.append(f"FIXTURE_INVALID_BASE64:{sub}[{idx}].data")
                else:
                    _walk(v, sub)
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")
        elif isinstance(node, str):
            errors.extend(_find_hygiene_errors_in_text(node, path))

    _walk(dict(fixture), "fixture")
    return errors


@dataclasses.dataclass(frozen=True)
class HistoryReplayPolicy:
    enabled: bool
    card_id: str
    corpus_dir: str
    replay_timeout_seconds: int
    require_full_inventory: bool
    workflow_id_pattern: str

    @classmethod
    def from_env(cls, env_cfg: Mapping[str, Any]) -> "HistoryReplayPolicy":
        return cls(
            enabled=bool(env_cfg["enabled"]),
            card_id=str(env_cfg["card_id"]),
            corpus_dir=str(env_cfg["corpus_dir"]),
            replay_timeout_seconds=int(env_cfg["replay_timeout_seconds"]),
            require_full_inventory=bool(env_cfg["require_full_inventory"]),
            workflow_id_pattern=str(env_cfg["workflow_id_pattern"]),
        )


@dataclasses.dataclass(frozen=True)
class CorpusReplayResult:
    ok: bool
    replayed_count: int
    failures: tuple[dict[str, str], ...] = ()
    violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "replayed_count": self.replayed_count,
            "failures": [dict(f) for f in self.failures],
            "violations": list(self.violations),
        }


@dataclasses.dataclass(frozen=True)
class CorpusRefreshResult:
    ok: bool
    added: tuple[str, ...]
    preserved: tuple[str, ...]
    violations: tuple[str, ...] = ()


async def capture_workflow_history_fixture(
    *,
    fixture_id: str,
    workflow_cls: type,
    workflow_arg: Any,
    activities: Iterable[Callable[..., Any]] = (),
    version_tag: str = "v1",
    active_patches: Iterable[str] = (),
    namespace: str = "fam-plt",
) -> dict[str, Any]:
    """Capture a workflow execution history from an isolated ephemeral time-skipping Temporal server."""
    defn = workflow._Definition.must_from_class(workflow_cls)
    wf_name = defn.name or workflow_cls.__name__
    wf_id = f"capture-{fixture_id}-{uuid.uuid4().hex[:8]}"
    queue = f"capture-q-{uuid.uuid4().hex[:8]}"

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[workflow_cls],
            activities=list(activities),
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = await env.client.start_workflow(
                defn.run_fn,
                workflow_arg,
                id=wf_id,
                task_queue=queue,
            )
            await asyncio.wait_for(handle.result(), timeout=30.0)
            raw_hist = await handle.fetch_history()

    scrubbed_hist = scrub_history_dict(raw_hist.to_json_dict())
    fixture = {
        "fixture_id": fixture_id,
        "workflow_name": wf_name,
        "version_tag": version_tag,
        "namespace": namespace,
        "active_patches": sorted(set(str(p) for p in active_patches)),
        "workflow_id": wf_id,
        "history": scrubbed_hist,
    }
    errs = validate_history_fixture_hygiene(fixture)
    if errs:
        raise ValueError(f"captured fixture failed secret hygiene validation: {errs}")
    return fixture


def write_history_fixture(path: pathlib.Path, fixture: Mapping[str, Any]) -> None:
    errs = validate_history_fixture_hygiene(fixture)
    if errs:
        raise ValueError(f"refusing to write unhygienic history fixture: {errs}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(fixture, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _pinpoint_mismatched_event_id(history_dict: Mapping[str, Any], failure_msg: str) -> str:
    events = history_dict.get("events", ())
    m = SCHEDULED_EVENT_NAME_RE.search(failure_msg)
    if m:
        target_name = m.group(1)
        for ev in events:
            act_attr = ev.get("activityTaskScheduledEventAttributes") or {}
            if (act_attr.get("activityType") or {}).get("name") == target_name:
                return str(ev.get("eventId", "1"))
            child_attr = ev.get("startChildWorkflowExecutionInitiatedEventAttributes") or {}
            if (child_attr.get("workflowType") or {}).get("name") == target_name:
                return str(ev.get("eventId", "1"))
    for ev in reversed(list(events)):
        if ev.get("eventType") in (
            "EVENT_TYPE_ACTIVITY_TASK_SCHEDULED",
            "EVENT_TYPE_TIMER_STARTED",
            "EVENT_TYPE_WORKFLOW_TASK_COMPLETED",
        ):
            return str(ev.get("eventId", "1"))
    return "1"


async def replay_history_corpus(
    *,
    corpus_dir: pathlib.Path,
    workflows: Iterable[type],
    policy: HistoryReplayPolicy,
    expected_workflows: Iterable[str] = (),
) -> CorpusReplayResult:
    """Run offline in-memory Temporal Replayer across every JSON history fixture in corpus_dir."""
    if not policy.enabled:
        return CorpusReplayResult(
            ok=False,
            replayed_count=0,
            violations=("HISTORY_REPLAY_DISABLED_FAIL_CLOSED",),
        )

    cdir = pathlib.Path(corpus_dir)
    fixture_files = sorted(p for p in cdir.iterdir() if p.is_file() and p.suffix == ".json") if cdir.is_dir() else []

    loaded_fixtures: list[dict[str, Any]] = []
    violations: list[str] = []
    seen_workflows: set[str] = set()

    for fpath in fixture_files:
        try:
            fx = json.loads(fpath.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            violations.append(f"CORPUS_JSON_CORRUPT:{fpath.name}")
            continue
        h_errs = validate_history_fixture_hygiene(fx)
        if h_errs:
            violations.extend(f"{fpath.name}:{e}" for e in h_errs)
            continue
        seen_workflows.add(str(fx["workflow_name"]))
        loaded_fixtures.append(fx)

    if policy.require_full_inventory:
        for req_wf in expected_workflows:
            if req_wf not in seen_workflows:
                violations.append(f"MISSING_WORKFLOW_FIXTURE:{req_wf}")

    if violations:
        return CorpusReplayResult(
            ok=False,
            replayed_count=0,
            violations=tuple(violations),
        )

    replayer = Replayer(
        workflows=list(workflows),
        workflow_runner=UnsandboxedWorkflowRunner(),
    )
    failures: list[dict[str, str]] = []
    replayed = 0

    for fx in loaded_fixtures:
        wf_hist = WorkflowHistory.from_json(str(fx["workflow_id"]), fx["history"])
        rep_res = await asyncio.wait_for(
            replayer.replay_workflow(wf_hist, raise_on_replay_failure=False),
            timeout=float(policy.replay_timeout_seconds),
        )
        replayed += 1
        if rep_res.replay_failure is not None:
            msg = _mask_string(str(rep_res.replay_failure))
            ev_id = _pinpoint_mismatched_event_id(fx["history"], msg)
            failures.append(
                {
                    "fixture_id": str(fx["fixture_id"]),
                    "workflow_name": str(fx["workflow_name"]),
                    "version_tag": str(fx["version_tag"]),
                    "event_id": ev_id,
                    "reason": msg,
                }
            )

    return CorpusReplayResult(
        ok=(len(failures) == 0),
        replayed_count=replayed,
        failures=tuple(failures),
    )


def _append_audit(audit_path: pathlib.Path, action: str, details: dict[str, Any]) -> None:
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    prev_hash = GENESIS_HASH
    if audit_path.is_file():
        lines = [ln for ln in audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if lines:
            prev_hash = json.loads(lines[-1]).get("entry_hash", GENESIS_HASH)
    entry: dict[str, Any] = {
        "action": action,
        "card_id": "PLT-213",
        "details": json.loads(_mask_string(_canonical_json(details))),
        "prev_hash": prev_hash,
    }
    entry["entry_hash"] = _sha256_text(_canonical_json(entry))
    with audit_path.open("a", encoding="utf-8") as fh:
        fh.write(_canonical_json(entry) + "\n")


def verify_replay_audit_chain(audit_path: pathlib.Path) -> list[str]:
    if not audit_path.is_file():
        return []
    errors: list[str] = []
    expected_prev = GENESIS_HASH
    for idx, raw in enumerate(audit_path.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError:
            errors.append(f"AUDIT_JSON_CORRUPT:line={idx}")
            continue
        if rec.get("prev_hash") != expected_prev:
            errors.append(f"AUDIT_PREV_HASH_MISMATCH:line={idx}")
        recorded = rec.pop("entry_hash", "")
        computed = _sha256_text(_canonical_json(rec))
        if recorded != computed:
            errors.append(f"AUDIT_ENTRY_HASH_MISMATCH:line={idx}")
        expected_prev = recorded
    return errors


def refresh_history_corpus(
    *,
    corpus_dir: pathlib.Path,
    additions: Mapping[str, Mapping[str, Any]],
    deletions: Iterable[str] = (),
    open_runs_lookup: Callable[[str, str], int],
    audit_log_path: pathlib.Path,
) -> CorpusRefreshResult:
    """Append new patched workflow history fixtures while protecting fixtures with open runs."""
    cdir = pathlib.Path(corpus_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    existing: dict[str, dict[str, Any]] = {}
    for fpath in sorted(p for p in cdir.iterdir() if p.is_file() and p.suffix == ".json"):
        existing[fpath.stem] = json.loads(fpath.read_text(encoding="utf-8"))

    violations: list[str] = []
    for del_id in deletions:
        if del_id in existing:
            ns = str(existing[del_id].get("namespace", "fam-plt"))
            ver = str(existing[del_id].get("version_tag", "v1"))
            if open_runs_lookup(ns, ver) > 0:
                violations.append(f"RETENTION_OPEN_RUNS_PROTECTED:{del_id}")

    for add_id, new_fx in additions.items():
        h_errs = validate_history_fixture_hygiene(new_fx)
        if h_errs:
            violations.extend(f"{add_id}:{e}" for e in h_errs)
        if add_id in existing:
            ns = str(existing[add_id].get("namespace", "fam-plt"))
            ver = str(existing[add_id].get("version_tag", "v1"))
            if open_runs_lookup(ns, ver) > 0:
                violations.append(f"RETENTION_OPEN_RUNS_PROTECTED:{add_id}")

    if violations:
        _append_audit(audit_log_path, "refresh_refused", {"violations": violations})
        return CorpusRefreshResult(
            ok=False,
            added=(),
            preserved=tuple(sorted(existing.keys())),
            violations=tuple(violations),
        )

    for del_id in deletions:
        target = cdir / f"{del_id}.json"
        if target.is_file():
            target.unlink()
            existing.pop(del_id, None)

    added_ids: list[str] = []
    for add_id, new_fx in sorted(additions.items()):
        write_history_fixture(cdir / f"{add_id}.json", new_fx)
        added_ids.append(add_id)

    _append_audit(
        audit_log_path,
        "refresh_applied",
        {"added": added_ids, "preserved": sorted(existing.keys())},
    )
    return CorpusRefreshResult(
        ok=True,
        added=tuple(added_ids),
        preserved=tuple(sorted(existing.keys())),
    )


class HistoryReplayActivities:
    """Temporal activities running the offline in-memory Replayer over the committed corpus."""

    def __init__(self, *, corpus_dir: pathlib.Path, policy: HistoryReplayPolicy) -> None:
        self._corpus_dir = pathlib.Path(corpus_dir)
        self._policy = policy

    @activity.defn(name="run_corpus_replayer")
    async def run_corpus_replayer(self, params: dict[str, Any]) -> dict[str, Any]:
        res = await replay_committed_default_corpus(
            corpus_dir=self._corpus_dir,
            policy=self._policy,
        )
        return res.to_dict()


@workflow.defn(name="HistoryReplayAssuranceWorkflow")
class HistoryReplayAssuranceWorkflow:
    """Deterministic Temporal workflow orchestrating CI recorded-history replay checks."""

    @workflow.run
    async def run(self, params: dict[str, Any]) -> dict[str, Any]:
        retry_policy = RetryPolicy(
            initial_interval=datetime.timedelta(seconds=1),
            backoff_coefficient=2.0,
            maximum_interval=datetime.timedelta(seconds=30),
            maximum_attempts=3,
        )
        return await workflow.execute_activity(
            "run_corpus_replayer",
            params,
            start_to_close_timeout=datetime.timedelta(seconds=30),
            retry_policy=retry_policy,
        )


def default_committed_corpus_workflows() -> tuple[type, ...]:
    from orchestrator.github_polling_intake import GitHubPollingIntakeWorkflow

    return (GitHubPollingIntakeWorkflow, HistoryReplayAssuranceWorkflow)


async def replay_committed_default_corpus(
    *,
    corpus_dir: pathlib.Path,
    policy: HistoryReplayPolicy,
) -> CorpusReplayResult:
    wfs = default_committed_corpus_workflows()
    names = tuple(workflow._Definition.must_from_class(w).name or w.__name__ for w in wfs)
    return await replay_history_corpus(
        corpus_dir=corpus_dir,
        workflows=wfs,
        policy=policy,
        expected_workflows=names,
    )


REQUIRED_DOSSIER_MARKERS = (
    "PLT-213",
    "UC-PLT-97",
    "PLT-FS-48",
    "PLT-F142",
    "Replayer",
    "NondeterminismError",
    "HistoryReplayAssuranceWorkflow",
    "RETENTION_OPEN_RUNS_PROTECTED",
    "SECRET_HYGIENE_VIOLATION",
    "CHIEF_HISTORY_REPLAY_CORPUS_DIR",
    "[REDACTED]",
)


def validate_history_replay_markdown(markdown_text: str) -> list[str]:
    """Validate canonical PLT-213 adoption dossier completeness and strict anonymity."""
    errors: list[str] = []
    for marker in REQUIRED_DOSSIER_MARKERS:
        if marker not in markdown_text:
            errors.append(f"missing required dossier marker: {marker}")
    if EMAIL_LEAK_RE.search(markdown_text):
        errors.append("strict anonymity violation: personal email detected")
    if "/Users/" in markdown_text or "/home/" in markdown_text:
        errors.append("strict anonymity violation: host path detected")
    for pat in SECRET_PATTERNS:
        if pat.search(markdown_text):
            errors.append("secret leak violation: token-like pattern detected")
    return errors
