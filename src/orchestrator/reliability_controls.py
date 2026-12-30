"""PLT-751 (UC-PLT-751): Temporal-native reliability controls (stale-lock recovery, DLQ, heartbeat failover, FIFO throttling).

Zero Redis, zero new runtime dependencies; all thresholds come from the single config loader.
"""
from __future__ import annotations

from collections import deque
import datetime as dt
from datetime import timedelta
import json
import os
import pathlib
import re
import time
from typing import Any, Callable, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from .mask import mask as _mask

_REQUIRED_ORDER_FIELDS = ("Card", "Family", "Repository", "Scope")


def _now_utc() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _default_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


# ---------------------------------------------------------------------------
# FP2: Stale feed lock lease recovery (>300s) & Dead-letter quarantine
# ---------------------------------------------------------------------------

class FeedLockLeaseStore:
    """File-backed per-family feed lock leases with >300s stale recovery and append-only recovery log."""

    def __init__(
        self,
        locks_dir: str | pathlib.Path,
        *,
        lease_ttl_s: float = 300.0,
        recovery_log: str | pathlib.Path | None = None,
    ) -> None:
        self.locks_dir = pathlib.Path(locks_dir)
        self.lease_ttl_s = float(lease_ttl_s)
        self.recovery_log = pathlib.Path(recovery_log) if recovery_log is not None else (self.locks_dir / "recovery.jsonl")

    def _lock_file(self, family: str) -> pathlib.Path:
        return self.locks_dir / f"chief-{str(family).strip().lower()}.lock"

    def _read_lease(self, path: pathlib.Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
            return obj if isinstance(obj, dict) else None
        except (OSError, ValueError):
            return None

    def _log_recovery(self, record: Mapping[str, Any]) -> None:
        self.recovery_log.parent.mkdir(parents=True, exist_ok=True)
        with self.recovery_log.open("a", encoding="utf-8") as fh:
            fh.write(_mask(json.dumps(dict(record), sort_keys=True)) + "\n")

    def acquire(
        self,
        family: str,
        *,
        holder: str,
        pid: int | None = None,
        now_epoch: float | None = None,
        pid_alive: Callable[[int], bool] | None = None,
    ) -> dict[str, Any]:
        fam = str(family).strip().upper()
        now = time.time() if now_epoch is None else float(now_epoch)
        alive_fn = pid_alive or _default_pid_alive
        self.locks_dir.mkdir(parents=True, exist_ok=True)
        lf = self._lock_file(fam)
        existing = self._read_lease(lf)
        if existing is not None:
            age = now - float(existing.get("acquired_epoch") or 0.0)
            ex_pid = int(existing.get("pid") or 0)
            if age <= self.lease_ttl_s or alive_fn(ex_pid):
                return {"acquired": False, "family": fam, "holder": existing.get("holder"), "age_s": round(age, 2)}
            lf.unlink(missing_ok=True)
            self._log_recovery(
                {"ts": _now_utc(), "event": "stale_lock_reclaimed", "family": fam, "prev_holder": existing.get("holder"), "age_s": round(age, 2)}
            )
        lease = {"family": fam, "holder": str(holder), "pid": int(os.getpid() if pid is None else pid), "acquired_epoch": now}
        tmp = lf.with_suffix(".tmp")
        tmp.write_text(json.dumps(lease, sort_keys=True), encoding="utf-8")
        os.replace(tmp, lf)
        return {"acquired": True, **lease}

    def release(self, family: str, *, holder: str) -> bool:
        lf = self._lock_file(family)
        existing = self._read_lease(lf)
        if existing is None or str(existing.get("holder") or "") != str(holder):
            return False
        lf.unlink(missing_ok=True)
        return True

    def recover_stale_locks(
        self,
        *,
        now_epoch: float | None = None,
        pid_alive: Callable[[int], bool] | None = None,
    ) -> dict[str, Any]:
        now = time.time() if now_epoch is None else float(now_epoch)
        alive_fn = pid_alive or _default_pid_alive
        reclaimed: list[dict[str, Any]] = []
        active: list[str] = []
        if not self.locks_dir.is_dir():
            return {"reclaimed": reclaimed, "active": active}
        for lf in sorted(self.locks_dir.glob("chief-*.lock")):
            lease = self._read_lease(lf)
            if lease is None:
                lf.unlink(missing_ok=True)
                rec = {"ts": _now_utc(), "event": "corrupt_lock_reclaimed", "file": lf.name}
                self._log_recovery(rec)
                reclaimed.append(rec)
                continue
            fam = str(lease.get("family") or lf.stem.removeprefix("chief-")).upper()
            age = now - float(lease.get("acquired_epoch") or 0.0)
            pid = int(lease.get("pid") or 0)
            if age > self.lease_ttl_s and not alive_fn(pid):
                lf.unlink(missing_ok=True)
                rec = {
                    "ts": _now_utc(),
                    "event": "stale_lock_reclaimed",
                    "family": fam,
                    "holder": str(lease.get("holder") or ""),
                    "pid": pid,
                    "age_s": round(age, 2),
                }
                self._log_recovery(rec)
                reclaimed.append(rec)
            else:
                active.append(fam)
        return {"reclaimed": reclaimed, "active": active}


class DeadLetterQuarantine:
    """Validates order specs and atomically quarantines malformed files with structured metadata."""

    def __init__(self, quarantine_dir: str | pathlib.Path) -> None:
        self.quarantine_dir = pathlib.Path(quarantine_dir)

    def validate_order_file(self, path: pathlib.Path) -> dict[str, Any]:
        if not path.is_file():
            return {"ok": False, "reasons": ["file_missing"]}
        text = path.read_text(encoding="utf-8", errors="replace")
        reasons: list[str] = []
        if not text.strip():
            return {"ok": False, "reasons": ["empty_spec"]}
        first_line = text.splitlines()[0].strip()
        if not first_line.startswith("ORDERS v"):
            reasons.append("missing_orders_header")
        for field in _REQUIRED_ORDER_FIELDS:
            if not re.search(rf"(?im)^{re.escape(field)}\s*:\s*\S+", text):
                reasons.append(f"missing_field:{field}")
        return {"ok": len(reasons) == 0, "reasons": reasons}

    def quarantine_if_malformed(self, path: pathlib.Path) -> dict[str, Any]:
        check = self.validate_order_file(path)
        if check["ok"]:
            return {"quarantined": False, "path": str(path)}
        self.quarantine_dir.mkdir(parents=True, exist_ok=True)
        dest = self.quarantine_dir / path.name
        reason_file = self.quarantine_dir / f"{path.name}.reason.json"
        os.replace(path, dest)
        meta = {"ts": _now_utc(), "original_name": path.name, "reasons": check["reasons"]}
        reason_file.write_text(json.dumps(meta, indent=1, sort_keys=True), encoding="utf-8")
        return {
            "quarantined": True,
            "quarantined_path": str(dest),
            "reason_path": str(reason_file),
            "reasons": check["reasons"],
        }


# ---------------------------------------------------------------------------
# FP3: Chief worker heartbeat monitoring (60s) with standby failover hook
# ---------------------------------------------------------------------------

class WorkerHeartbeatMonitor:
    """Tracks per-family worker heartbeats and triggers standby failover once per outage."""

    def __init__(
        self,
        *,
        timeout_s: float = 60.0,
        on_failover: Callable[[str, str, str, float], Any] | None = None,
    ) -> None:
        self.timeout_s = float(timeout_s)
        self._on_failover = on_failover
        self._heartbeats: dict[str, dict[str, Any]] = {}
        self._standbys: dict[str, str] = {}
        self._failed_over: set[str] = set()

    def register_standby(self, family: str, standby_worker_id: str) -> None:
        self._standbys[str(family).strip().upper()] = str(standby_worker_id).strip()

    def record_heartbeat(self, family: str, worker_id: str, *, now_epoch: float | None = None) -> None:
        fam = str(family).strip().upper()
        now = time.time() if now_epoch is None else float(now_epoch)
        self._heartbeats[fam] = {"worker_id": str(worker_id), "last_epoch": now}
        self._failed_over.discard(fam)

    def evaluate(self, *, now_epoch: float | None = None) -> dict[str, Any]:
        now = time.time() if now_epoch is None else float(now_epoch)
        stale: list[dict[str, Any]] = []
        healthy: list[str] = []
        for fam, info in sorted(self._heartbeats.items()):
            elapsed = now - float(info["last_epoch"])
            if elapsed > self.timeout_s:
                standby = self._standbys.get(fam, f"standby-{fam.lower()}")
                triggered = fam not in self._failed_over
                if triggered:
                    self._failed_over.add(fam)
                    if self._on_failover is not None:
                        self._on_failover(fam, str(info["worker_id"]), standby, round(elapsed, 2))
                stale.append(
                    {
                        "family": fam,
                        "worker_id": info["worker_id"],
                        "standby": standby,
                        "elapsed_s": round(elapsed, 2),
                        "failover_triggered": triggered,
                    }
                )
            else:
                healthy.append(fam)
        return {"stale": stale, "healthy": healthy}


# ---------------------------------------------------------------------------
# FP4: Per-family workflow concurrency throttling (max 3) with FIFO backlog
# ---------------------------------------------------------------------------

class FamilyConcurrencyThrottle:
    """Caps active workflows per family at `max_concurrent` (default 3) with strict FIFO queueing."""

    def __init__(self, *, max_concurrent: int = 3) -> None:
        if int(max_concurrent) < 1:
            raise ValueError("max_concurrent must be >= 1")
        self.max_concurrent = int(max_concurrent)
        self._active: dict[str, list[str]] = {}
        self._queues: dict[str, deque[dict[str, Any]]] = {}

    def submit(self, family: str, workflow_id: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        fam = str(family).strip().upper()
        wid = str(workflow_id).strip()
        act = self._active.setdefault(fam, [])
        q = self._queues.setdefault(fam, deque())
        if wid in act:
            return {"status": "already_active", "family": fam, "workflow_id": wid}
        if any(item["workflow_id"] == wid for item in q):
            return {"status": "already_queued", "family": fam, "workflow_id": wid}
        if len(act) < self.max_concurrent:
            act.append(wid)
            return {"status": "started", "family": fam, "workflow_id": wid, "active_count": len(act)}
        q.append({"workflow_id": wid, "payload": dict(payload or {})})
        return {"status": "queued", "family": fam, "workflow_id": wid, "queue_depth": len(q)}

    def complete(self, family: str, workflow_id: str) -> dict[str, Any]:
        fam = str(family).strip().upper()
        wid = str(workflow_id).strip()
        act = self._active.setdefault(fam, [])
        q = self._queues.setdefault(fam, deque())
        removed = wid in act
        if removed:
            act.remove(wid)
        promoted = None
        if len(act) < self.max_concurrent and q:
            nxt = q.popleft()
            act.append(nxt["workflow_id"])
            promoted = nxt
        return {"removed": removed, "promoted": promoted, "active_count": len(act), "queue_depth": len(q)}

    def snapshot(self, family: str) -> dict[str, Any]:
        fam = str(family).strip().upper()
        return {
            "family": fam,
            "max_concurrent": self.max_concurrent,
            "active": list(self._active.get(fam, [])),
            "queued": [item["workflow_id"] for item in self._queues.get(fam, deque())],
        }


# ---------------------------------------------------------------------------
# Temporal-native reliability sweep activity & workflow
# ---------------------------------------------------------------------------

@activity.defn
def reliability_controls_sweep_activity(payload: dict[str, Any]) -> dict[str, Any]:
    """Run one bounded stale-lock recovery pass inside a Temporal activity."""
    store = FeedLockLeaseStore(
        payload["locks_dir"],
        lease_ttl_s=float(payload.get("stale_lock_ttl_s") or 300.0),
        recovery_log=payload.get("recovery_log"),
    )
    res = store.recover_stale_locks(now_epoch=payload.get("now_epoch"))
    return {"reclaimed_count": len(res["reclaimed"]), "reclaimed": res["reclaimed"], "active": res["active"]}


@workflow.defn(name="ReliabilityControlsWorkflow")
class ReliabilityControlsWorkflow:
    """Temporal-native workflow executing bounded reliability control sweeps."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await workflow.execute_activity(
            reliability_controls_sweep_activity,
            dict(payload),
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=RetryPolicy(
                initial_interval=timedelta(seconds=2),
                backoff_coefficient=2.0,
                maximum_interval=timedelta(seconds=20),
                maximum_attempts=2,
            ),
        )
