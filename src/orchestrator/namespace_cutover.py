"""Temporal-native family namespace registry, search-attribute verification, change-only intake polling, and phased cutover (PLT-748).

Trace: UC-PLT-748 / PLT-FS-748 / PLT-F-748.
Supersedes conflicting prior PRs #109 and #110 on current main.
Strictly Temporal-native; zero new runtime dependencies; zero Redis.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import pathlib
import re
from typing import Any, Callable, Mapping, Sequence

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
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
    from . import debt_escalation as _de
    from .mask import mask as _mask

WORKFLOW_ID_PATTERN = "/plt/namespace-cutover/orchestrator/v01/{activity}"
_VALID_NS_RE = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
_CUTOVER_HOOKS: dict[str, Any] = {}

CUTOVER_RETRY_POLICY = RetryPolicy(
    maximum_attempts=3,
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=30),
    non_retryable_error_types=["NamespaceConfigError", "NamespaceVerificationError", "ValueError"],
)


class NamespaceConfigError(ValueError):
    """Fail-closed error for unknown family or malformed Temporal namespace configuration."""


class NamespaceVerificationError(RuntimeError):
    """Fail-closed error when a target family namespace lacks verified custom search attributes."""


@dataclass(frozen=True)
class FamilyNamespaceEntry:
    """Registry entry mapping one product family to its dedicated and fallback Temporal namespaces."""

    family: str
    dedicated_namespace: str
    fallback_namespace: str
    task_queue: str
    cutover_enabled: bool = False


@dataclass(frozen=True)
class SearchAttributeVerification:
    """Result of scanning a Temporal namespace for required custom search attributes."""

    namespace: str
    ok: bool
    present: tuple[str, ...]
    missing: tuple[str, ...]
    reason: str


def set_namespace_cutover_hooks(**hooks: Any) -> dict[str, Any]:
    """Install optional runtime hooks (used by worker boot and unit/journey tests)."""
    for k, v in hooks.items():
        if v is not None:
            _CUTOVER_HOOKS[k] = v
    return dict(_CUTOVER_HOOKS)


def clear_namespace_cutover_hooks() -> None:
    """Clear all namespace cutover runtime hooks."""
    _CUTOVER_HOOKS.clear()


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write_json(path: pathlib.Path, obj: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(dict(obj), sort_keys=True, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: pathlib.Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _validate_ns(ns: str) -> str:
    cleaned = str(ns or "").strip()
    if not _VALID_NS_RE.match(cleaned):
        raise NamespaceConfigError(f"Invalid Temporal namespace identifier: {ns!r}")
    return cleaned


def build_family_namespace_registry(
    orch_cfg: Mapping[str, Any],
    *,
    env_cfg: Mapping[str, Any] | None = None,
    state_store: CutoverStateStore | None = None,
) -> dict[str, FamilyNamespaceEntry]:
    """Build config-driven family-to-namespace registry with safe agentops default and per-family cutover toggles."""
    cfg = dict(env_cfg) if env_cfg is not None else _cfg_mod.family_namespace_env()
    fallback_ns = _validate_ns(str(cfg["default_namespace"]))
    enabled_set = {str(f).strip().upper() for f in (cfg.get("cutover_enabled_families") or set())}
    overrides = dict(cfg.get("registry_overrides") or {})

    persisted = state_store.snapshot() if state_store is not None else {}

    discovered: dict[str, str] = {"PLT": "chief-plt"}
    for entry in orch_cfg.get("repos") or []:
        if not isinstance(entry, Mapping) or not entry.get("enabled", True):
            continue
        fam = str(entry.get("chief") or entry.get("slug") or "").strip().upper()
        if not fam:
            continue
        queue = str(entry.get("queue") or f"chief-{fam.lower()}").strip()
        discovered.setdefault(fam, queue)
    for ba_fam in ("PLT-BA", "BDAT-BA"):
        discovered.setdefault(ba_fam, f"chief-{ba_fam.lower()}")

    registry: dict[str, FamilyNamespaceEntry] = {}
    for fam in sorted(discovered):
        dedicated = _validate_ns(overrides.get(fam, f"fam-{fam.lower()}"))
        st = persisted.get(fam)
        if isinstance(st, Mapping) and "enabled" in st:
            cutover_on = bool(st["enabled"])
        else:
            cutover_on = fam in enabled_set
        registry[fam] = FamilyNamespaceEntry(
            family=fam,
            dedicated_namespace=dedicated,
            fallback_namespace=fallback_ns,
            task_queue=discovered[fam],
            cutover_enabled=cutover_on,
        )
    return registry


def resolve_family_namespace(
    family: str,
    *,
    registry: Mapping[str, FamilyNamespaceEntry],
    verified_namespaces: set[str] | None = None,
) -> dict[str, Any]:
    """Resolve active Temporal namespace for a family (fail closed on unknown family or unverified cutover)."""
    fam = str(family or "").strip().upper()
    entry = registry.get(fam)
    if entry is None:
        raise NamespaceConfigError(f"Unknown product family for namespace resolution: {family!r}")
    if not entry.cutover_enabled:
        return {
            "family": fam,
            "namespace": entry.fallback_namespace,
            "dedicated_namespace": entry.dedicated_namespace,
            "task_queue": entry.task_queue,
            "mode": "shared_agentops",
            "uses_agentops": entry.fallback_namespace == "agentops",
        }
    if verified_namespaces is not None and entry.dedicated_namespace not in verified_namespaces:
        raise NamespaceVerificationError(
            f"Refusing cutover for {fam}: namespace {entry.dedicated_namespace} is not search-attribute verified"
        )
    return {
        "family": fam,
        "namespace": entry.dedicated_namespace,
        "dedicated_namespace": entry.dedicated_namespace,
        "task_queue": entry.task_queue,
        "mode": "dedicated_family",
        "uses_agentops": False,
    }


def verify_namespace_search_attributes(
    namespace: str,
    *,
    inspector: Callable[[str], Mapping[str, Any]],
    required_attrs: Sequence[str] | None = None,
    family: str = "",
    debt_store: Any = None,
) -> tuple[SearchAttributeVerification, str]:
    """Scan target namespace for required custom search attributes; fail closed and record actionable debt on gaps."""
    ns = _validate_ns(namespace)
    required = tuple(required_attrs or _cfg_mod.family_namespace_env()["required_search_attributes"])
    debt_id = ""
    try:
        info = inspector(ns)
    except Exception as exc:
        reason = _mask(f"namespace_inspect_error:{ns}:{exc}")[:180]
        ver = SearchAttributeVerification(ns, False, (), required, reason)
        if debt_store is not None:
            rec = debt_store.record_debt(
                family=str(family or "PLT").strip().upper(),
                repo="COPUR/chief-orchestrator",
                card_key=f"{str(family or 'PLT').strip().upper()}-NS",
                gate="namespace_cutover",
                finding=f"namespace_sa_inspect_failed:{ns}:{reason}",
                severity="major",
                src_ref=f"namespace:{ns}",
            )
            debt_id = str(rec.get("debt_id") or "")
        return ver, debt_id

    if not isinstance(info, Mapping) or not bool(info.get("exists", False)):
        ver = SearchAttributeVerification(ns, False, (), required, f"namespace {ns} does not exist")
        if debt_store is not None:
            rec = debt_store.record_debt(
                family=str(family or "PLT").strip().upper(),
                repo="COPUR/chief-orchestrator",
                card_key=f"{str(family or 'PLT').strip().upper()}-NS",
                gate="namespace_cutover",
                finding=f"namespace_missing:{ns}",
                severity="major",
                src_ref=f"namespace:{ns}",
            )
            debt_id = str(rec.get("debt_id") or "")
        return ver, debt_id

    raw_attrs = info.get("attributes") or {}
    present_set = set(raw_attrs.keys()) if isinstance(raw_attrs, Mapping) else {str(x) for x in raw_attrs}
    present = tuple(sorted(a for a in required if a in present_set))
    missing = tuple(sorted(a for a in required if a not in present_set))
    if missing:
        reason = f"missing required search attributes in {ns}: {', '.join(missing)}"
        ver = SearchAttributeVerification(ns, False, present, missing, reason)
        if debt_store is not None:
            rec = debt_store.record_debt(
                family=str(family or "PLT").strip().upper(),
                repo="COPUR/chief-orchestrator",
                card_key=f"{str(family or 'PLT').strip().upper()}-NS",
                gate="namespace_cutover",
                finding=f"namespace_sa_missing:{ns}:{','.join(missing)}"[:240],
                severity="major",
                src_ref=f"namespace:{ns}",
            )
            debt_id = str(rec.get("debt_id") or "")
        return ver, debt_id

    return SearchAttributeVerification(ns, True, present, (), "verified"), ""


async def inspect_temporal_namespace_attributes(client: Any, namespace: str) -> dict[str, Any]:
    """Query live Temporal workflow/operator services for namespace existence and custom search attributes."""
    from temporalio.api.operatorservice.v1 import ListSearchAttributesRequest
    from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest

    ns = _validate_ns(namespace)
    await client.workflow_service.describe_namespace(DescribeNamespaceRequest(namespace=ns))
    sa = await client.operator_service.list_search_attributes(ListSearchAttributesRequest(namespace=ns))
    return {"exists": True, "attributes": dict(getattr(sa, "custom_attributes", {}) or {})}


class CutoverStateStore:
    """Durable phased per-family namespace cutover state store with safe rollback to agentops."""

    def __init__(self, path: str | pathlib.Path) -> None:
        self.path = pathlib.Path(path)

    def snapshot(self) -> dict[str, Any]:
        return _read_json(self.path)

    def activate_family_cutover(
        self,
        family: str,
        *,
        registry: Mapping[str, FamilyNamespaceEntry],
        inspector: Callable[[str], Mapping[str, Any]],
        required_attrs: Sequence[str] | None = None,
        debt_store: Any = None,
    ) -> dict[str, Any]:
        fam = str(family or "").strip().upper()
        entry = registry.get(fam)
        if entry is None:
            raise NamespaceConfigError(f"Unknown family for cutover activation: {family!r}")

        ver, debt_id = verify_namespace_search_attributes(
            entry.dedicated_namespace,
            inspector=inspector,
            required_attrs=required_attrs,
            family=fam,
            debt_store=debt_store,
        )
        state = self.snapshot()
        prev = dict(state.get(fam) or {})
        history = list(prev.get("history") or [])

        if not ver.ok:
            history.append(
                {
                    "action": "activate_refused",
                    "namespace": entry.dedicated_namespace,
                    "missing": list(ver.missing),
                    "debt_id": debt_id,
                    "ts": _now_utc(),
                }
            )
            state[fam] = {
                "enabled": False,
                "active_namespace": entry.fallback_namespace,
                "target_namespace": entry.dedicated_namespace,
                "verified_sa": False,
                "updated_at": _now_utc(),
                "history": history[-20:],
            }
            _atomic_write_json(self.path, state)
            return {
                "family": fam,
                "activated": False,
                "active_namespace": entry.fallback_namespace,
                "target_namespace": entry.dedicated_namespace,
                "verified_sa": False,
                "missing_attributes": list(ver.missing),
                "reason": ver.reason,
                "debt_id": debt_id,
            }

        history.append(
            {
                "action": "activated",
                "namespace": entry.dedicated_namespace,
                "ts": _now_utc(),
            }
        )
        state[fam] = {
            "enabled": True,
            "active_namespace": entry.dedicated_namespace,
            "target_namespace": entry.dedicated_namespace,
            "verified_sa": True,
            "updated_at": _now_utc(),
            "history": history[-20:],
        }
        _atomic_write_json(self.path, state)
        return {
            "family": fam,
            "activated": True,
            "active_namespace": entry.dedicated_namespace,
            "target_namespace": entry.dedicated_namespace,
            "verified_sa": True,
            "missing_attributes": [],
            "reason": "verified",
            "debt_id": "",
        }

    def rollback_family_cutover(
        self,
        family: str,
        *,
        registry: Mapping[str, FamilyNamespaceEntry],
        reason: str = "owner_rollback",
    ) -> dict[str, Any]:
        fam = str(family or "").strip().upper()
        entry = registry.get(fam)
        if entry is None:
            raise NamespaceConfigError(f"Unknown family for cutover rollback: {family!r}")
        state = self.snapshot()
        prev = dict(state.get(fam) or {})
        history = list(prev.get("history") or [])
        history.append(
            {
                "action": "rollback",
                "from_namespace": prev.get("active_namespace", entry.dedicated_namespace),
                "to_namespace": entry.fallback_namespace,
                "reason": _mask(reason)[:120],
                "ts": _now_utc(),
            }
        )
        state[fam] = {
            "enabled": False,
            "active_namespace": entry.fallback_namespace,
            "target_namespace": entry.dedicated_namespace,
            "verified_sa": bool(prev.get("verified_sa", False)),
            "updated_at": _now_utc(),
            "history": history[-20:],
        }
        _atomic_write_json(self.path, state)
        return {
            "family": fam,
            "rolled_back": True,
            "active_namespace": entry.fallback_namespace,
            "reason": _mask(reason)[:120],
        }


def compute_directory_digest(
    directory: str | pathlib.Path,
    *,
    extensions: tuple[str, ...] = (".md", ".json", ".yaml", ".yml"),
) -> dict[str, Any]:
    """Compute a deterministic digest of non-hidden files in an intake directory."""
    d = pathlib.Path(directory)
    if not d.is_dir():
        return {"digest": hashlib.sha256(b"missing").hexdigest(), "file_count": 0, "files": []}
    h = hashlib.sha256()
    matched: list[pathlib.Path] = []
    for entry in sorted(d.iterdir(), key=lambda p: p.name):
        if entry.name.startswith(".") or not entry.is_file():
            continue
        if extensions and entry.suffix.lower() not in extensions:
            continue
        matched.append(entry)
        st = entry.stat()
        content_hash = hashlib.sha256(entry.read_bytes()).hexdigest()
        h.update(f"{entry.name}|{st.st_size}|{content_hash}\n".encode("utf-8"))
    return {"digest": h.hexdigest(), "file_count": len(matched), "files": matched}


class ChangeOnlyIntakePoller:
    """Short-circuits idle intake directory polls when the directory content digest is unchanged."""

    def __init__(self, state_path: str | pathlib.Path) -> None:
        self.state_path = pathlib.Path(state_path)

    def poll_directory(
        self,
        directory: str | pathlib.Path,
        *,
        parse_fn: Callable[[list[pathlib.Path]], Sequence[Any]],
        extensions: tuple[str, ...] = (".md", ".json", ".yaml", ".yml"),
    ) -> dict[str, Any]:
        d = pathlib.Path(directory).resolve()
        key = hashlib.sha256(str(d).encode("utf-8")).hexdigest()[:16]
        snap = compute_directory_digest(d, extensions=extensions)
        state = _read_json(self.state_path)
        prev = state.get(key) if isinstance(state.get(key), Mapping) else {}
        if prev.get("digest") == snap["digest"]:
            return {
                "changed": False,
                "skipped": True,
                "digest": snap["digest"],
                "file_count": snap["file_count"],
                "parsed_count": 0,
                "items": [],
            }
        parsed = list(parse_fn(list(snap["files"])))
        state[key] = {
            "digest": snap["digest"],
            "file_count": snap["file_count"],
            "checked_at": _now_utc(),
        }
        _atomic_write_json(self.state_path, state)
        return {
            "changed": True,
            "skipped": False,
            "digest": snap["digest"],
            "file_count": snap["file_count"],
            "parsed_count": len(parsed),
            "items": parsed,
        }


@activity.defn(name="namespace_cutover_preflight_activity")
def namespace_cutover_preflight_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Verify search attributes for a family's target namespace and activate cutover iff verified."""
    env_cfg = _cfg_mod.family_namespace_env()
    orch_cfg = _cfg_mod.load()
    store = CutoverStateStore(env_cfg["cutover_state_path"])
    registry = build_family_namespace_registry(orch_cfg, env_cfg=env_cfg, state_store=store)
    debt_store = _CUTOVER_HOOKS.get("debt_store")
    if debt_store is None:
        debt_store = _de.open_debt_store(orch_cfg)
    inspector = _CUTOVER_HOOKS.get("sa_inspector")
    if inspector is None:
        inspector = lambda ns: {"exists": False, "attributes": {}}
    return store.activate_family_cutover(
        str(payload.get("family") or ""),
        registry=registry,
        inspector=inspector,
        required_attrs=env_cfg["required_search_attributes"],
        debt_store=debt_store,
    )


@activity.defn(name="namespace_cutover_rollback_activity")
def namespace_cutover_rollback_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Roll back a family's namespace cutover cleanly to the shared default namespace (agentops)."""
    env_cfg = _cfg_mod.family_namespace_env()
    orch_cfg = _cfg_mod.load()
    store = CutoverStateStore(env_cfg["cutover_state_path"])
    registry = build_family_namespace_registry(orch_cfg, env_cfg=env_cfg, state_store=store)
    return store.rollback_family_cutover(
        str(payload.get("family") or ""),
        registry=registry,
        reason=str(payload.get("reason") or "owner_rollback"),
    )


@activity.defn(name="namespace_start_family_workflow_activity")
def namespace_start_family_workflow_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Resolve a family's active Temporal namespace and dispatch the workflow into that namespace."""
    env_cfg = _cfg_mod.family_namespace_env()
    orch_cfg = _cfg_mod.load()
    store = CutoverStateStore(env_cfg["cutover_state_path"])
    registry = build_family_namespace_registry(orch_cfg, env_cfg=env_cfg, state_store=store)
    fam = str(payload.get("family") or "").strip().upper()
    snap = store.snapshot()
    verified = {
        str(v["active_namespace"])
        for v in snap.values()
        if isinstance(v, Mapping) and bool(v.get("verified_sa")) and v.get("active_namespace")
    }
    resolved = resolve_family_namespace(fam, registry=registry, verified_namespaces=verified)
    starter = _CUTOVER_HOOKS.get("workflow_starter")
    wf_id = str(payload.get("workflow_id") or "")
    wf_payload = dict(payload.get("payload") or {})
    if starter is not None:
        return dict(starter(resolved["namespace"], fam, wf_id, wf_payload))
    return {"started": False, "namespace": resolved["namespace"], "family": fam, "workflow_id": wf_id}


@activity.defn(name="change_only_intake_poll_activity")
def change_only_intake_poll_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Poll an intake directory only when its digest changed since the last poll."""
    env_cfg = _cfg_mod.family_namespace_env()
    poller = ChangeOnlyIntakePoller(env_cfg["intake_digest_state_path"])
    directory = str(payload.get("directory") or "").strip()
    parser = _CUTOVER_HOOKS.get("intake_parser") or (lambda files: [p.name for p in files])
    return poller.poll_directory(directory, parse_fn=parser)


@workflow.defn(name="FamilyNamespaceCutoverWorkflow")
class FamilyNamespaceCutoverWorkflow:
    """Temporal-native phased family namespace cutover and rollback workflow."""

    def __init__(self) -> None:
        self._status: dict[str, Any] = {"state": "init"}

    @workflow.query
    def status(self) -> dict[str, Any]:
        return dict(self._status)

    @workflow.run
    async def run(self, cfg: dict[str, Any]) -> dict[str, Any]:
        action = str(cfg.get("action") or "activate").strip().lower()
        if action == "rollback":
            res = await workflow.execute_activity(
                "namespace_cutover_rollback_activity",
                {"family": cfg.get("family"), "reason": cfg.get("reason", "owner_rollback")},
                start_to_close_timeout=timedelta(seconds=60),
                retry_policy=CUTOVER_RETRY_POLICY,
            )
            self._status = {"state": "rolled_back", **res}
            return dict(res)

        res = await workflow.execute_activity(
            "namespace_cutover_preflight_activity",
            {"family": cfg.get("family")},
            start_to_close_timeout=timedelta(seconds=120),
            retry_policy=CUTOVER_RETRY_POLICY,
        )
        if res.get("activated") and cfg.get("start_workflow_id"):
            dispatch = await workflow.execute_activity(
                "namespace_start_family_workflow_activity",
                {
                    "family": cfg.get("family"),
                    "workflow_id": cfg.get("start_workflow_id"),
                    "payload": cfg.get("start_payload") or {},
                },
                start_to_close_timeout=timedelta(seconds=120),
                retry_policy=CUTOVER_RETRY_POLICY,
            )
            res = {**res, "dispatch": dispatch}
        self._status = {"state": "active" if res.get("activated") else "refused", **res}
        return dict(res)


@workflow.defn(name="ChangeOnlyIntakePollWorkflow")
class ChangeOnlyIntakePollWorkflow:
    """Temporal-native change-only intake poll workflow avoiding visibility overhead on idle ticks."""

    @workflow.run
    async def run(self, cfg: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            "change_only_intake_poll_activity",
            {"directory": str(cfg.get("directory") or "")},
            start_to_close_timeout=timedelta(seconds=120),
            retry_policy=CUTOVER_RETRY_POLICY,
        )


async def ensure_namespace_cutover_schedule(
    client: Any,
    *,
    env_cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Idempotently ensure Temporal Schedule for periodic change-only intake polling (overlap SKIP)."""
    cfg = dict(env_cfg) if env_cfg is not None else _cfg_mod.family_namespace_env()
    sid = str(cfg["cutover_schedule_id"])
    iv = int(cfg["cutover_interval_s"])
    tq = str(cfg.get("task_queue") or "chief-plt")
    sched = Schedule(
        action=ScheduleActionStartWorkflow(
            ChangeOnlyIntakePollWorkflow.run,
            {"directory": str(cfg.get("intake_dir") or "")},
            id=WORKFLOW_ID_PATTERN.format(activity=sid),
            task_queue=tq,
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(seconds=iv))]),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
        state=ScheduleState(paused=False),
    )
    try:
        await client.create_schedule(sid, sched)
        return {"schedule_id": sid, "interval_s": iv, "overlap_policy": "SKIP", "already_exists": False}
    except Exception as exc:
        if "already exists" in str(exc).lower():
            return {"schedule_id": sid, "interval_s": iv, "overlap_policy": "SKIP", "already_exists": True}
        raise
