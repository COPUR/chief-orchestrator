"""Tier 3 multi-runner inner-DinD cache reclamation & duplicate disk-emergency coalescing (PLT-292).

Breaks the self-amplifying agent-host disk emergency cascade (`95.6% before -> 94.3% after;
Runners paused until below 90%`):
1. Prunes unused inner builder cache and unused inner images across ALL idle self-hosted CI runner
   DinD containers (`copur-runner-*`), re-verifying runner idleness immediately before every inner
   prune command so mid-flight jobs are never disrupted;
2. Removes old exited non-protected containers while NEVER touching Docker volumes, busy runners,
   or protected stateful containers (`kaneo`, `temporal`, `postgres`, `agent-squads`, `redis`);
3. Coalesces repeat high-disk sweeps (`95.0% -> 93.7%`, `95.6% -> 94.3%`, ...) onto a single active
   emergency episode (`active-disk-episode.json`) so zero duplicate `S3` backlog cards are spawned;
4. Provides a fail-closed dispatch circuit-breaker (`check_dispatch_allowed`) refusing workspace-cloning
   dispatches while runners remain paused (`>= 90.0%`), automatically releasing once usage drops `< 90.0%`.
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import os
import pathlib
import re
from typing import Any, Callable, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

PROTECTED_CONTAINER_RE = re.compile(
    r"kaneo|temporal|postgres|agent-squads|redis|keycloak|vault|minio",
    re.I,
)
GENESIS_HASH = "0" * 64

_EMAIL_LEAK_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook)\.[A-Za-z]{2,}", re.I)
_SECRET_RE = re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{10,}\b|\bsk-[A-Za-z0-9]{16,}\b")


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _atomic_write_json(path: pathlib.Path, obj: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(_canonical_json(obj) + "\n", encoding="utf-8")
    os.replace(tmp, path)


@dataclasses.dataclass(frozen=True)
class RunnerDindEmergencyPolicy:
    enabled: bool
    card_id: str
    runner_prefix: str
    tier3_used_pct: float
    resume_below_pct: float
    stopped_container_min_age_minutes: int

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> RunnerDindEmergencyPolicy:
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            runner_prefix=str(cfg["runner_prefix"]),
            tier3_used_pct=float(cfg["tier3_used_pct"]),
            resume_below_pct=float(cfg["resume_below_pct"]),
            stopped_container_min_age_minutes=int(cfg["stopped_container_min_age_minutes"]),
        )


@dataclasses.dataclass(frozen=True)
class RunnerDindSweepResult:
    ok: bool
    disk_used_pct_before: float
    disk_used_pct_after: float
    paused: bool
    resumed: bool
    card_created: bool
    coalesced_readings_count: int
    pruned_runners: tuple[str, ...]
    aborted_busy_runners: tuple[str, ...]
    removed_exited_containers: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "disk_used_pct_before": self.disk_used_pct_before,
            "disk_used_pct_after": self.disk_used_pct_after,
            "paused": self.paused,
            "resumed": self.resumed,
            "card_created": self.card_created,
            "coalesced_readings_count": self.coalesced_readings_count,
            "pruned_runners": list(self.pruned_runners),
            "aborted_busy_runners": list(self.aborted_busy_runners),
            "removed_exited_containers": list(self.removed_exited_containers),
        }


class RunnerDindEmergencyReclaimer:
    """Prunes idle self-hosted CI runner DinD daemons and coalesces active Tier 3 disk emergencies."""

    def __init__(
        self,
        *,
        policy: RunnerDindEmergencyPolicy,
        state_dir: pathlib.Path,
        audit_log_path: pathlib.Path,
        disk_pct_probe: Callable[[], float],
        docker_runner: Callable[[list[str]], tuple[int, str, str]],
        card_creator: Callable[[str, str], None] | None = None,
    ) -> None:
        self._policy = policy
        self._state_dir = pathlib.Path(state_dir)
        self._audit_log_path = pathlib.Path(audit_log_path)
        self._disk_pct_probe = disk_pct_probe
        self._docker_runner = docker_runner
        self._card_creator = card_creator

    @property
    def _episode_path(self) -> pathlib.Path:
        return self._state_dir / "active-disk-episode.json"

    @property
    def _pause_flag(self) -> pathlib.Path:
        return self._state_dir / "runner-paused"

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

    def check_dispatch_allowed(self) -> dict[str, Any]:
        """Circuit-breaker preventing clone-spawning dispatches while Tier 3 pause is active."""
        if self._pause_flag.is_file():
            return {"allowed": False, "reason": "DISK_EMERGENCY_RUNNERS_PAUSED"}
        return {"allowed": True, "reason": "ok"}

    def _is_runner_idle(self, container_name: str) -> bool:
        rc_top, out_top, _ = self._docker_runner(["docker", "top", container_name, "-eo", "pid,comm,args"])
        if rc_top != 0 or not out_top.strip():
            return False
        if "Runner.Worker" in out_top or "Runner.Listener" not in out_top:
            return False
        rc_inner, out_inner, _ = self._docker_runner(
            ["docker", "exec", container_name, "docker", "ps", "-q"]
        )
        if rc_inner != 0 or out_inner.strip():
            return False
        return True

    def _list_containers(self) -> list[dict[str, Any]]:
        rc, out, _ = self._docker_runner(["docker", "ps", "-a", "--format", "{{json .}}"])
        if rc != 0:
            return []
        rows: list[dict[str, Any]] = []
        for line in out.splitlines():
            if line.strip():
                rows.append(json.loads(line))
        return rows

    def _load_episode(self) -> dict[str, Any] | None:
        if not self._episode_path.is_file():
            return None
        return json.loads(self._episode_path.read_text(encoding="utf-8"))

    def run_sweep(self, *, dry_run: bool = False) -> RunnerDindSweepResult:
        before_pct = round(float(self._disk_pct_probe()), 1)
        if not self._policy.enabled:
            return RunnerDindSweepResult(
                ok=False,
                disk_used_pct_before=before_pct,
                disk_used_pct_after=before_pct,
                paused=self._pause_flag.is_file(),
                resumed=False,
                card_created=False,
                coalesced_readings_count=0,
                pruned_runners=(),
                aborted_busy_runners=(),
                removed_exited_containers=(),
            )

        self._state_dir.mkdir(parents=True, exist_ok=True)
        was_paused = self._pause_flag.is_file()
        in_emergency = before_pct >= self._policy.tier3_used_pct or (
            was_paused and before_pct >= self._policy.resume_below_pct
        )

        if in_emergency and not dry_run:
            self._pause_flag.write_text("paused\n", encoding="utf-8")

        pruned_runners: list[str] = []
        aborted_busy: list[str] = []
        removed_containers: list[str] = []

        if in_emergency:
            for row in self._list_containers():
                cname = str(row.get("Names") or "").strip()
                cstate = str(row.get("State") or "").strip().lower()
                age_min = int(row.get("AgeMinutes") or 0)
                if not cname:
                    continue

                if cstate == "running" and cname.startswith(self._policy.runner_prefix):
                    if not self._is_runner_idle(cname):
                        continue
                    if dry_run:
                        pruned_runners.append(cname)
                        continue
                    # Re-check immediately before inner prune in case a job started mid-inspection
                    if not self._is_runner_idle(cname):
                        aborted_busy.append(cname)
                        continue
                    self._docker_runner(
                        ["docker", "exec", cname, "docker", "builder", "prune", "--all", "--force"]
                    )
                    self._docker_runner(
                        ["docker", "exec", cname, "docker", "image", "prune", "--all", "--force"]
                    )
                    pruned_runners.append(cname)
                elif (
                    cstate in ("exited", "dead")
                    and not cname.startswith(self._policy.runner_prefix)
                    and not PROTECTED_CONTAINER_RE.search(cname)
                    and age_min >= self._policy.stopped_container_min_age_minutes
                ):
                    if not dry_run:
                        rc_rm, _, _ = self._docker_runner(["docker", "rm", cname])
                        if rc_rm == 0:
                            removed_containers.append(cname)
                    else:
                        removed_containers.append(cname)

        after_pct = round(float(self._disk_pct_probe()), 1)
        card_created = False
        resumed = False
        readings_count = 0

        if not dry_run:
            if after_pct < self._policy.resume_below_pct:
                if self._pause_flag.is_file() or was_paused:
                    self._pause_flag.unlink(missing_ok=True)
                    self._episode_path.unlink(missing_ok=True)
                    resumed = True
            elif in_emergency or self._pause_flag.is_file():
                self._pause_flag.write_text("paused\n", encoding="utf-8")
                ep = self._load_episode()
                reading = {"before_pct": before_pct, "after_pct": after_pct}
                if ep is None:
                    ep = {"active": True, "readings": [reading]}
                    _atomic_write_json(self._episode_path, ep)
                    readings_count = 1
                    desc = (
                        f"Tier 3 emergency cleanup ran on the agent-host. "
                        f"Disk used {before_pct:.1f}% before, {after_pct:.1f}% after. "
                        f"Runners paused until below {self._policy.resume_below_pct:.0f}%."
                    )
                    if self._card_creator is not None:
                        self._card_creator("Agent-host disk emergency: tier 3 cleanup ran", desc)
                    card_created = True
                else:
                    readings = list(ep.get("readings") or [])
                    readings.append(reading)
                    ep["readings"] = readings
                    _atomic_write_json(self._episode_path, ep)
                    readings_count = len(readings)

        paused_now = self._pause_flag.is_file()
        self._append_audit(
            "runner_dind_emergency_sweep",
            {
                "before_pct": before_pct,
                "after_pct": after_pct,
                "paused": paused_now,
                "resumed": resumed,
                "card_created": card_created,
                "coalesced_readings_count": readings_count,
                "pruned_runners_count": len(pruned_runners),
                "aborted_busy_count": len(aborted_busy),
                "removed_exited_count": len(removed_containers),
            },
        )
        return RunnerDindSweepResult(
            ok=True,
            disk_used_pct_before=before_pct,
            disk_used_pct_after=after_pct,
            paused=paused_now,
            resumed=resumed,
            card_created=card_created,
            coalesced_readings_count=readings_count,
            pruned_runners=tuple(pruned_runners),
            aborted_busy_runners=tuple(aborted_busy),
            removed_exited_containers=tuple(removed_containers),
        )


class RunnerDindEmergencyActivities:
    """Temporal activities for multi-runner DinD emergency sweeps."""

    def __init__(self, reclaimer: RunnerDindEmergencyReclaimer) -> None:
        self._reclaimer = reclaimer

    @activity.defn(name="run_runner_dind_emergency_sweep")
    async def run_runner_dind_emergency_sweep(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._reclaimer.run_sweep(dry_run=bool(payload.get("dry_run", False))).to_dict()


@workflow.defn(name="RunnerDindEmergencyWorkflow")
class RunnerDindEmergencyWorkflow:
    """Deterministic Temporal workflow orchestrating runner DinD emergency reclamation."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        retry_policy = RetryPolicy(
            initial_interval=datetime.timedelta(seconds=1),
            backoff_coefficient=2.0,
            maximum_interval=datetime.timedelta(seconds=30),
            maximum_attempts=2,
        )
        return await workflow.execute_activity(
            "run_runner_dind_emergency_sweep",
            payload,
            start_to_close_timeout=datetime.timedelta(seconds=120),
            retry_policy=retry_policy,
        )


REQUIRED_DOSSIER_MARKERS = (
    "PLT-292",
    "95.6%",
    "94.3%",
    "90%",
    "RunnerDindEmergencyWorkflow",
    "RunnerDindEmergencyReclaimer",
    "DISK_EMERGENCY_RUNNERS_PAUSED",
    "active-disk-episode.json",
    "copur-runner-",
)


def validate_runner_dind_dossier_markdown(markdown_text: str) -> list[str]:
    """Validate canonical PLT-292 dossier completeness and strict anonymity."""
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
