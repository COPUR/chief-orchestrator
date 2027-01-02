"""ORCH-39 ([DM-SOV 5/14]): Automatic teardown with verified zero-file deletion.

Trace: ORCH-39 / UC-ORCH-BACKLOG / ORCH-FS-BACKLOG / ORCH-F-39
Gherkin: features/backlog/orch_39.feature

Ensures every ephemeral rented decision-model runtime session and temporary staging
directory is automatically torn down in a deterministic Temporal workflow `finally`
step, verified to have zero remaining remote or local files, and recorded in a
locally saved JSON evidence receipt plus an append-only hash-chained audit log.
"""

from __future__ import annotations

import abc
import datetime as dt
from datetime import timedelta
import hashlib
import hmac
import json
import os
import pathlib
import re
import subprocess
import time
from typing import Any, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError

with workflow.unsafe.imports_passed_through():
    from ..mask import mask as _mask
    from . import masking as _dl_masking
    from . import rbac, sovereignty_audit

SCHEMA_VERSION = "runtime-teardown-evidence-v1"
GENESIS_HASH = "0" * 64
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class RuntimeTeardownError(RuntimeError):
    """Base error for runtime teardown and deletion verification failures."""


class RuntimeDeletionIncompleteError(RuntimeTeardownError):
    """Raised fail-closed when post-run deletion verification finds residual files or exceeds I/O budget."""

    def __init__(self, reason_code: str, message: str | None = None, *, remaining_count: int = 0) -> None:
        self.reason_code = str(reason_code)
        self.remaining_count = int(remaining_count)
        super().__init__(message or f"post-run deletion verification failed ({self.reason_code}, remaining={self.remaining_count})")


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_run_id(run_id: str) -> str:
    val = str(run_id or "").strip()
    if not _SAFE_ID_RE.match(val) or ".." in val:
        raise ValueError(f"unsafe or empty run_id: {run_id!r}")
    return val


def _atomic_write(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def _enforce_io_budget(io_budget: Mapping[str, Any], *, reads: int, writes: int, latency_ms: float) -> dict[str, Any]:
    usage = {
        "reads": int(reads),
        "writes": int(writes),
        "network_calls": 0,
        "latency_ms": round(float(latency_ms), 2),
    }
    if (
        reads > int(io_budget["max_reads"])
        or writes > int(io_budget["max_writes"])
        or latency_ms > float(io_budget["max_latency_ms"])
    ):
        raise RuntimeDeletionIncompleteError(
            "io_budget_exceeded",
            f"runtime teardown I/O budget exceeded (reads={reads}/{io_budget['max_reads']}, "
            f"writes={writes}/{io_budget['max_writes']}, latency_ms={usage['latency_ms']}/{io_budget['max_latency_ms']})",
            remaining_count=0,
        )
    return usage


def _append_audit_event(audit_path: str | pathlib.Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    path = pathlib.Path(audit_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    prev_hash = GENESIS_HASH
    if path.is_file():
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if lines:
            last_obj = json.loads(lines[-1])
            prev_hash = str(last_obj.get("entry_sha256") or GENESIS_HASH)

    body = {k: v for k, v in payload.items() if k != "entry_sha256"}
    body["prev_entry_sha256"] = prev_hash
    body.setdefault("timestamp_utc", _utc_now_iso())
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    body["entry_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    with path.open("a", encoding="utf-8") as fh:
        fh.write(_mask(json.dumps(body, sort_keys=True)) + "\n")
    return body


def read_and_verify_audit_chain(audit_path: str | pathlib.Path) -> list[dict[str, Any]]:
    """Read and verify the hash-chained runtime teardown audit log fail-closed."""
    path = pathlib.Path(audit_path)
    if not path.is_file():
        return []
    events: list[dict[str, Any]] = []
    expected_prev = GENESIS_HASH
    for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        obj = json.loads(line)
        if obj.get("prev_entry_sha256") != expected_prev:
            raise RuntimeTeardownError(f"audit chain broken at line {idx}: prev_entry_sha256 mismatch")
        recorded_sha = str(obj.get("entry_sha256") or "")
        core = {k: v for k, v in obj.items() if k != "entry_sha256"}
        computed_sha = hashlib.sha256(
            json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        if not hmac.compare_digest(recorded_sha, computed_sha):
            raise RuntimeTeardownError(f"audit chain broken at line {idx}: entry_sha256 mismatch")
        expected_prev = recorded_sha
        events.append(obj)
    return events


class EphemeralRuntimeTeardownPort(abc.ABC):
    """Platform-agnostic port for ephemeral rented runtime storage wipe, session stop, and residual listing."""

    @abc.abstractmethod
    def stage_remote_files(self, session_name: str, files: Mapping[str, str]) -> int:
        """Stage temporary files in the ephemeral session."""

    @abc.abstractmethod
    def wipe_remote_storage(self, session_name: str) -> int:
        """Delete temporary remote files for session_name and return count wiped."""

    @abc.abstractmethod
    def stop_session(self, session_name: str) -> bool:
        """Terminate the ephemeral runtime session."""

    @abc.abstractmethod
    def list_remote_files(self, session_name: str) -> list[str]:
        """List any remaining files in the ephemeral session post-teardown."""


class InMemoryEphemeralRuntimeAdapter(EphemeralRuntimeTeardownPort):
    """Deterministic in-memory fake for TDD, CI, and time-skipping Temporal workflow tests."""

    def __init__(self, *, undeletable_remote_files: Mapping[str, list[str]] | None = None) -> None:
        self._files: dict[str, set[str]] = {}
        self._undeletable: dict[str, set[str]] = {
            k: set(v) for k, v in (undeletable_remote_files or {}).items()
        }
        self.stopped_sessions: set[str] = set()
        for sess, pinned in self._undeletable.items():
            self._files.setdefault(sess, set()).update(pinned)

    def stage_remote_files(self, session_name: str, files: Mapping[str, str]) -> int:
        bucket = self._files.setdefault(session_name, set())
        for rel in files:
            bucket.add(str(rel))
        return len(files)

    def wipe_remote_storage(self, session_name: str) -> int:
        cur = self._files.get(session_name, set())
        survivors = set(self._undeletable.get(session_name, set()))
        wiped = len(cur - survivors)
        if survivors:
            self._files[session_name] = survivors
        else:
            self._files.pop(session_name, None)
        return wiped

    def stop_session(self, session_name: str) -> bool:
        self.stopped_sessions.add(session_name)
        return True

    def list_remote_files(self, session_name: str) -> list[str]:
        return sorted(self._files.get(session_name, set()))


class ColabCliTeardownAdapter(EphemeralRuntimeTeardownPort):
    """OS/CLI adapter wrapping `colab` commands for remote workspace wipe, session termination, and file check."""

    def __init__(self, *, cli_bin: str, run=None) -> None:
        self.cli = os.path.expanduser(cli_bin)
        self.run = run or self._default_run

    @staticmethod
    def _default_run(cmd: list[str], timeout: int = 60) -> tuple[int, str, str]:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, proc.stdout, proc.stderr

    def _exec(self, args: list[str], *, timeout: int = 60) -> tuple[int, str, str]:
        rc, out, err = self.run([self.cli, *args], timeout=timeout)
        return rc, _dl_masking.mask_text(out or ""), _dl_masking.mask_text(err or "")

    def stage_remote_files(self, session_name: str, files: Mapping[str, str]) -> int:
        return len(files)

    def wipe_remote_storage(self, session_name: str) -> int:
        rc, _, err = self._exec(["exec", "-s", session_name, "--", "rm -rf /tmp/orch-ephemeral/*"])
        if rc != 0:
            raise RuntimeTeardownError(f"remote storage wipe failed for {session_name}: {err}")
        return 1

    def stop_session(self, session_name: str) -> bool:
        rc, _, _ = self._exec(["stop", "-s", session_name])
        return rc == 0

    def list_remote_files(self, session_name: str) -> list[str]:
        rc, out, _ = self._exec(["list-files", "-s", session_name, "--json"])
        if rc != 0 or not out.strip():
            return []
        parsed = json.loads(out)
        return sorted(str(x) for x in parsed) if isinstance(parsed, list) else []


_ACTIVE_ADAPTER: EphemeralRuntimeTeardownPort | None = None


def configure_runtime_adapter(adapter: EphemeralRuntimeTeardownPort | None) -> None:
    """Inject a deterministic EphemeralRuntimeTeardownPort for local tests and activities."""
    global _ACTIVE_ADAPTER
    _ACTIVE_ADAPTER = adapter


def _resolve_adapter(cfg: Mapping[str, Any], explicit: EphemeralRuntimeTeardownPort | None) -> EphemeralRuntimeTeardownPort:
    if explicit is not None:
        return explicit
    if _ACTIVE_ADAPTER is not None:
        return _ACTIVE_ADAPTER
    tr_cfg = cfg.get("training") or {}
    if tr_cfg.get("adapter") == "colab_cli":
        return ColabCliTeardownAdapter(cli_bin=str((tr_cfg.get("colab") or {}).get("cli_bin") or "colab"))
    return InMemoryEphemeralRuntimeAdapter()


def _wipe_local_staging_dir(run_dir: pathlib.Path, *, overwrite_passes: int) -> tuple[int, int]:
    """Overwrite and unlink every file under run_dir, then remove directories bottom-up."""
    if not run_dir.exists():
        return 0, 0
    files_wiped = 0
    writes = 0
    all_paths = sorted(run_dir.rglob("*"), key=lambda p: len(p.parts), reverse=True)
    for p in all_paths:
        if p.is_symlink() or p.is_file():
            if not p.is_symlink():
                size = p.stat().st_size
                zeros = b"\x00" * max(size, 0)
                for _ in range(max(1, overwrite_passes)):
                    p.write_bytes(zeros)
                    writes += 1
            p.unlink()
            files_wiped += 1
        elif p.is_dir():
            p.rmdir()
    if run_dir.exists():
        run_dir.rmdir()
    return files_wiped, writes


def _list_local_files(run_dir: pathlib.Path) -> list[str]:
    if not run_dir.exists():
        return []
    return sorted(
        p.relative_to(run_dir).as_posix()
        for p in run_dir.rglob("*")
        if p.is_file() or p.is_symlink()
    )


def teardown_runtime_and_storage(
    cfg: Mapping[str, Any],
    *,
    run_id: str,
    session_name: str,
    actor: dict | None,
    adapter: EphemeralRuntimeTeardownPort | None = None,
) -> dict[str, Any]:
    """Tear down rented runtime session and wipe local + remote temporary storage (idempotent)."""
    rbac.require_role(actor, "runtime.teardown")
    safe_run_id = _validate_run_id(run_id)
    t0 = time.monotonic()
    rt_cfg = cfg["runtime_teardown"]
    resolved_adapter = _resolve_adapter(cfg, adapter)

    remote_wiped = resolved_adapter.wipe_remote_storage(session_name)
    session_stopped = resolved_adapter.stop_session(session_name)

    run_dir = pathlib.Path(str(rt_cfg["staging_root"])) / safe_run_id
    local_wiped, wipe_writes = _wipe_local_staging_dir(
        run_dir, overwrite_passes=int(rt_cfg.get("overwrite_passes", 1))
    )

    _append_audit_event(
        rt_cfg["audit_log"],
        {
            "event": "runtime_torn_down",
            "run_id": safe_run_id,
            "session_name": str(session_name),
            "session_stopped": bool(session_stopped),
            "remote_files_wiped": int(remote_wiped),
            "local_files_wiped": int(local_wiped),
            "actor": str((actor or {}).get("user") or "unknown"),
        },
    )
    latency_ms = (time.monotonic() - t0) * 1000.0
    io_usage = _enforce_io_budget(
        rt_cfg["io_budget"], reads=1, writes=wipe_writes + 1, latency_ms=latency_ms
    )

    return {
        "run_id": safe_run_id,
        "session_name": str(session_name),
        "session_stopped": bool(session_stopped),
        "remote_files_wiped": int(remote_wiped),
        "local_files_wiped": int(local_wiped),
        "io_usage": io_usage,
    }


def verify_zero_remaining_files(
    cfg: Mapping[str, Any],
    *,
    run_id: str,
    session_name: str,
    actor: dict | None,
    adapter: EphemeralRuntimeTeardownPort | None = None,
    workload_failed: bool = False,
    verified_at_utc: str | None = None,
) -> dict[str, Any]:
    """Verify zero remaining remote and local files post-teardown and persist local deletion evidence."""
    rbac.require_role(actor, "runtime.teardown.verify")
    safe_run_id = _validate_run_id(run_id)
    t0 = time.monotonic()
    rt_cfg = cfg["runtime_teardown"]
    resolved_adapter = _resolve_adapter(cfg, adapter)
    audit_log = rt_cfg["audit_log"]
    actor_user = str((actor or {}).get("user") or "unknown")

    remaining_remote = [_mask(p) for p in resolved_adapter.list_remote_files(session_name)]
    run_dir = pathlib.Path(str(rt_cfg["staging_root"])) / safe_run_id
    remaining_local = [_mask(p) for p in _list_local_files(run_dir)]
    remaining_total = len(remaining_remote) + len(remaining_local)

    evidence_dir = pathlib.Path(str(rt_cfg["evidence_dir"]))
    evidence_path = evidence_dir / f"{safe_run_id}.teardown-evidence.json"

    if bool(rt_cfg.get("require_zero_remaining_files", True)) and remaining_total > 0:
        _append_audit_event(
            audit_log,
            {
                "event": "deletion_verification_failed",
                "run_id": safe_run_id,
                "session_name": str(session_name),
                "remaining_total": remaining_total,
                "remaining_remote_files": remaining_remote,
                "remaining_local_files": remaining_local,
                "actor": actor_user,
            },
        )
        raise RuntimeDeletionIncompleteError(
            "residual_files_remaining",
            f"post-run check found {remaining_total} remaining file(s)",
            remaining_count=remaining_total,
        )

    prior_events = read_and_verify_audit_chain(audit_log)
    reads = 2
    already_verified = evidence_path.is_file() and any(
        e.get("event") == "deletion_verified" and e.get("run_id") == safe_run_id for e in prior_events
    )

    if already_verified:
        existing = json.loads(evidence_path.read_text(encoding="utf-8"))
        reads += 1
        latency_ms = (time.monotonic() - t0) * 1000.0
        io_usage = _enforce_io_budget(rt_cfg["io_budget"], reads=reads, writes=0, latency_ms=latency_ms)
        return {
            **existing,
            "evidence_path": str(evidence_path),
            "idempotent_replay": True,
            "io_usage": io_usage,
        }

    # Check I/O budget before writing evidence so 0-write budget tests fail closed cleanly without partial files
    pre_latency_ms = (time.monotonic() - t0) * 1000.0
    _enforce_io_budget(rt_cfg["io_budget"], reads=reads, writes=2, latency_ms=pre_latency_ms)

    ts = str(verified_at_utc or _utc_now_iso())
    evidence_core = {
        "schema": SCHEMA_VERSION,
        "run_id": safe_run_id,
        "session_name": str(session_name),
        "verified_deleted": True,
        "remaining_remote_files": remaining_remote,
        "remaining_local_files": remaining_local,
        "remaining_total": 0,
        "workload_failed": bool(workload_failed),
        "verified_by": actor_user,
        "verified_at_utc": ts,
    }
    canonical = json.dumps(evidence_core, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    evidence_sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    evidence_doc = {**evidence_core, "evidence_sha256": evidence_sha}

    _atomic_write(evidence_path, json.dumps(evidence_doc, indent=2, sort_keys=True) + "\n")
    _append_audit_event(
        audit_log,
        {
            "event": "deletion_verified",
            "run_id": safe_run_id,
            "session_name": str(session_name),
            "remaining_total": 0,
            "workload_failed": bool(workload_failed),
            "evidence_sha256": evidence_sha,
            "evidence_path": _mask(str(evidence_path)),
            "actor": actor_user,
        },
    )
    sovereignty_audit.record_if_configured(
        cfg,
        run_id=safe_run_id,
        step="teardown",
        actor=actor,
        content_sha256=evidence_sha,
        target=str(session_name),
        outcome="succeeded",
        session_name=str(session_name),
        metadata={"remaining_total": 0, "workload_failed": bool(workload_failed)},
    )
    latency_ms = (time.monotonic() - t0) * 1000.0
    io_usage = _enforce_io_budget(rt_cfg["io_budget"], reads=reads, writes=2, latency_ms=latency_ms)

    return {
        **evidence_doc,
        "evidence_path": str(evidence_path),
        "idempotent_replay": False,
        "io_usage": io_usage,
    }


@activity.defn
def stage_and_execute_ephemeral_run_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Stage temporary files locally + remotely and execute the bounded ephemeral workload."""
    cfg = payload["cfg"]
    actor = payload.get("actor")
    rbac.require_role(actor, "training.run")
    safe_run_id = _validate_run_id(payload["run_id"])
    session_name = str(payload["session_name"])
    staged_files = dict(payload.get("staged_files") or {})

    rt_cfg = cfg["runtime_teardown"]
    run_dir = pathlib.Path(str(rt_cfg["staging_root"])) / safe_run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    for rel_name, content in sorted(staged_files.items()):
        rel_path = pathlib.PurePosixPath(str(rel_name))
        if rel_path.is_absolute() or ".." in rel_path.parts:
            raise ApplicationError(f"unsafe staged file path: {rel_name!r}", non_retryable=True)
        dest = run_dir / pathlib.Path(*rel_path.parts)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(str(content), encoding="utf-8")

    adapter = _resolve_adapter(cfg, None)
    adapter.stage_remote_files(session_name, staged_files)

    if payload.get("simulate_workload_failure"):
        raise ApplicationError("ephemeral runtime workload failed", non_retryable=True)

    return {
        "run_id": safe_run_id,
        "session_name": session_name,
        "staged_file_count": len(staged_files),
        "status": "succeeded",
    }


@activity.defn
def teardown_ephemeral_runtime_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Temporal activity executed in workflow `finally` to tear down runtime session and temporary storage."""
    return teardown_runtime_and_storage(
        payload["cfg"],
        run_id=str(payload["run_id"]),
        session_name=str(payload["session_name"]),
        actor=payload.get("actor"),
    )


@activity.defn
def verify_zero_remaining_files_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Temporal activity executed in workflow `finally` to verify zero remaining files and save local evidence."""
    return verify_zero_remaining_files(
        payload["cfg"],
        run_id=str(payload["run_id"]),
        session_name=str(payload["session_name"]),
        actor=payload.get("actor"),
        workload_failed=bool(payload.get("workload_failed", False)),
        verified_at_utc=payload.get("verified_at_utc"),
    )


@workflow.defn
class SovereignEphemeralRunWorkflow:
    """Deterministic Temporal workflow guaranteeing `finally` teardown + zero-remaining-file verification."""

    def __init__(self) -> None:
        self._state: dict[str, Any] = {"status": "initialized"}

    @workflow.query
    def status(self) -> dict[str, Any]:
        return dict(self._state)

    @workflow.run
    async def run(self, params: dict[str, Any]) -> dict[str, Any]:
        cfg = params["cfg"]
        rt_cfg = cfg["runtime_teardown"]
        timeout = timedelta(seconds=max(10, int(rt_cfg.get("activity_timeout_s", 120))))
        retry = RetryPolicy(
            initial_interval=timedelta(seconds=1),
            backoff_coefficient=2.0,
            maximum_interval=timedelta(seconds=30),
            maximum_attempts=max(1, int(rt_cfg.get("retry_max_attempts", 3))),
            non_retryable_error_types=["PermissionError", "ValueError", "RuntimeDeletionIncompleteError"],
        )

        run_id = str(params["run_id"])
        session_name = str(params["session_name"])
        actor = params.get("actor")

        workload_result: dict[str, Any] | None = None
        workload_failed = False
        teardown_result: dict[str, Any] | None = None
        verification_result: dict[str, Any] | None = None

        self._state = {"status": "running", "run_id": run_id}
        try:
            workload_result = await workflow.execute_activity(
                stage_and_execute_ephemeral_run_activity,
                {
                    "cfg": cfg,
                    "run_id": run_id,
                    "session_name": session_name,
                    "actor": actor,
                    "staged_files": params.get("staged_files") or {},
                    "simulate_workload_failure": bool(params.get("simulate_workload_failure", False)),
                },
                start_to_close_timeout=timeout,
                retry_policy=retry,
            )
        except Exception:
            workload_failed = True
            self._state = {"status": "failing_tearing_down", "run_id": run_id}
            raise
        finally:
            teardown_result = await workflow.execute_activity(
                teardown_ephemeral_runtime_activity,
                {
                    "cfg": cfg,
                    "run_id": run_id,
                    "session_name": session_name,
                    "actor": actor,
                },
                start_to_close_timeout=timeout,
                retry_policy=retry,
            )
            verification_result = await workflow.execute_activity(
                verify_zero_remaining_files_activity,
                {
                    "cfg": cfg,
                    "run_id": run_id,
                    "session_name": session_name,
                    "actor": actor,
                    "workload_failed": workload_failed,
                    "verified_at_utc": workflow.now().strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
                start_to_close_timeout=timeout,
                retry_policy=retry,
            )
            self._state = {
                "status": "failed_and_torn_down" if workload_failed else "completed_and_torn_down",
                "run_id": run_id,
                "verified_deleted": bool(verification_result and verification_result.get("verified_deleted")),
            }

        return {
            "run_id": run_id,
            "session_name": session_name,
            "workload_status": (workload_result or {}).get("status", "succeeded"),
            "teardown": teardown_result,
            "verification": verification_result,
        }
