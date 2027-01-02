"""Agent-host Tier 3 disk emergency cleanup, runner pause hysteresis, and episode deduplication (PLT-290).

Resolves the agent-host Tier 3 disk emergency root causes (`95.0% -> 93.7%`, runners paused until `< 90%`):
1. Safely reclaims finished, clean/published isolated dispatch workspaces (`isolated_workspaces_reclaimed`)
   and strips only regenerable cache directories (`.pytest_cache`, `__pycache__`, `.venv-ci`, `node_modules`,
   `target`) from finished workspaces that still carry unpublished source edits (`isolated_workspace_caches_reclaimed`);
2. Safely reclaims stale CLI `.system_generated/{steps,tasks}` output files (`cli_system_logs_reclaimed`)
   while always preserving `transcript_full.jsonl` and active open files;
3. Enforces hysteresis on `runner-paused` and `dispatch-hold` flags: sets them on Tier 3 (`>= 95.0%`),
   immediately auto-resumes if post-cleanup usage drops below `resume_below_pct` (`< 90.0%`), or keeps
   runners paused until a subsequent sweep drops below `90.0%`;
4. Emits at most ONE Kaneo emergency notice per active high-disk episode (preventing duplicate backlog spam),
   with logical-category-only metrics and a hash-chained audit trail.
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import os
import pathlib
import re
import shutil
import time
from typing import Any, Callable, Mapping

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

PROTECTED_NAME_RE = re.compile(
    r"backup|export|restore|temporal(?!-test-server)|kaneo|agent-work|chief-orch-runtime|chief-orch-live|^el206$|^el209d$",
    re.I,
)
RECLAIMABLE_TEMP_DIR_RE = re.compile(
    r"^(?:plt[0-9]+-venv|trivy-[0-9]+|tsx-[0-9]+|npm-[A-Za-z0-9._-]+|temporal-test-server-[A-Za-z0-9._-]+|pytest-of-[A-Za-z0-9._-]+|agy-intake-[A-Za-z0-9._-]+)$"
)
REGENERABLE_CACHE_DIRS: frozenset[str] = frozenset(
    {
        ".pytest_cache",
        "__pycache__",
        ".venv-ci",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
        "target",
    }
)
GENESIS_HASH = "0" * 64

_EMAIL_LEAK_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook)\.[A-Za-z]{2,}", re.I)
_SECRET_RE = re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{10,}\b|\bsk-[A-Za-z0-9]{16,}\b")


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _atomic_write_json(path: pathlib.Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(_canonical_json(payload) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _tree_bytes(path: pathlib.Path) -> int:
    if path.is_symlink() or not path.exists():
        return 0
    if path.is_file():
        try:
            return int(path.lstat().st_size)
        except OSError:
            return 0
    total = 0
    for dp, _dns, fns in os.walk(path, followlinks=False):
        for fn in fns:
            fp = pathlib.Path(dp) / fn
            if not fp.is_symlink():
                try:
                    total += int(fp.lstat().st_size)
                except OSError:
                    pass
    return total


def _newest_mtime(path: pathlib.Path) -> float:
    newest = path.lstat().st_mtime
    if path.is_dir() and not path.is_symlink():
        for dp, dns, fns in os.walk(path, followlinks=False):
            for name in dns + fns:
                child = pathlib.Path(dp) / name
                newest = max(newest, child.lstat().st_mtime)
    return newest


def _within_root(candidate: pathlib.Path, root: pathlib.Path) -> bool:
    rc = candidate.resolve()
    rr = root.resolve()
    return rc != rr and rr in rc.parents


def _is_in_use(candidate: pathlib.Path, open_paths: set[str]) -> bool:
    rc = str(candidate.resolve())
    for item in open_paths:
        clean = item.replace(" (deleted)", "")
        if clean == rc or clean.startswith(rc + "/") or rc.startswith(clean + "/"):
            return True
    return False


@dataclasses.dataclass(frozen=True)
class DiskEmergencyPolicy:
    enabled: bool
    card_id: str
    tier2_used_pct: float
    tier3_used_pct: float
    resume_below_pct: float
    stale_workspace_hours: int
    stale_steplog_hours: int

    @classmethod
    def from_env(cls, cfg: Mapping[str, Any]) -> DiskEmergencyPolicy:
        return cls(
            enabled=bool(cfg["enabled"]),
            card_id=str(cfg["card_id"]),
            tier2_used_pct=float(cfg["tier2_used_pct"]),
            tier3_used_pct=float(cfg["tier3_used_pct"]),
            resume_below_pct=float(cfg["resume_below_pct"]),
            stale_workspace_hours=int(cfg["stale_workspace_hours"]),
            stale_steplog_hours=int(cfg["stale_steplog_hours"]),
        )

    def tier_for(self, used_pct: float) -> int:
        if used_pct >= self.tier3_used_pct:
            return 3
        if used_pct >= self.tier2_used_pct:
            return 2
        return 1


@dataclasses.dataclass(frozen=True)
class DiskEmergencySweepResult:
    ok: bool
    tier: int
    disk_used_pct_before: float
    disk_used_pct_after: float
    paused: bool
    resumed: bool
    notice_sent: bool
    freed_bytes_by_category: dict[str, int]
    skipped_by_reason: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "tier": self.tier,
            "disk_used_pct_before": self.disk_used_pct_before,
            "disk_used_pct_after": self.disk_used_pct_after,
            "paused": self.paused,
            "resumed": self.resumed,
            "notice_sent": self.notice_sent,
            "freed_bytes_by_category": dict(sorted(self.freed_bytes_by_category.items())),
            "skipped_by_reason": dict(sorted(self.skipped_by_reason.items())),
        }


class DiskEmergencyGcEngine:
    """Generational disk emergency engine with isolated-workspace & CLI-log reclaimers and pause hysteresis."""

    def __init__(
        self,
        *,
        policy: DiskEmergencyPolicy,
        state_dir: pathlib.Path,
        workspaces_root: pathlib.Path,
        cli_brain_root: pathlib.Path,
        temp_root: pathlib.Path,
        audit_log_path: pathlib.Path,
        disk_pct_probe: Callable[[], float],
        open_paths_probe: Callable[[], set[str]],
        workspace_saved_probe: Callable[[pathlib.Path], bool] | None = None,
        notice_sink: Callable[[str], None] | None = None,
    ) -> None:
        self._policy = policy
        self._state_dir = pathlib.Path(state_dir)
        self._workspaces_root = pathlib.Path(workspaces_root)
        self._cli_brain_root = pathlib.Path(cli_brain_root)
        self._temp_root = pathlib.Path(temp_root)
        self._audit_log_path = pathlib.Path(audit_log_path)
        self._disk_pct_probe = disk_pct_probe
        self._open_paths_probe = open_paths_probe
        self._workspace_saved_probe = workspace_saved_probe if workspace_saved_probe is not None else (lambda _p: False)
        self._notice_sink = notice_sink

    @property
    def _pause_flag(self) -> pathlib.Path:
        return self._state_dir / "runner-paused"

    @property
    def _dispatch_hold(self) -> pathlib.Path:
        return self._state_dir / "dispatch-hold"

    @property
    def _episode_file(self) -> pathlib.Path:
        return self._state_dir / "emergency-episode.json"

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

    def _set_pause_flags(self, active: bool) -> bool:
        self._state_dir.mkdir(parents=True, exist_ok=True)
        if active:
            changed = not self._pause_flag.exists()
            self._pause_flag.write_text("paused\n", encoding="utf-8")
            self._dispatch_hold.write_text("paused\n", encoding="utf-8")
            return changed
        was_paused = self._pause_flag.exists() or self._dispatch_hold.exists()
        for fp in (self._pause_flag, self._dispatch_hold, self._episode_file):
            if fp.exists():
                fp.unlink()
        return was_paused

    def _episode_notified(self) -> bool:
        if not self._episode_file.is_file():
            return False
        data = json.loads(self._episode_file.read_text(encoding="utf-8"))
        return bool(data.get("notified"))

    def _mark_episode_notified(self, before_pct: float, after_pct: float) -> None:
        _atomic_write_json(
            self._episode_file,
            {"notified": True, "before_pct": before_pct, "after_pct": after_pct},
        )

    def _reclaim_isolated_workspaces(
        self,
        *,
        now: float,
        min_age_seconds: float,
        open_paths: set[str],
        dry_run: bool,
        freed: dict[str, int],
        skipped: dict[str, int],
    ) -> None:
        if not self._workspaces_root.is_dir() or self._workspaces_root.is_symlink():
            return
        for fam_dir in sorted(self._workspaces_root.iterdir()):
            if fam_dir.is_symlink() or not fam_dir.is_dir():
                continue
            for run_dir in sorted(fam_dir.iterdir()):
                if not run_dir.name.startswith("run-"):
                    continue
                if run_dir.is_symlink() or not _within_root(run_dir, self._workspaces_root):
                    skipped["unsafe_symlink_or_escape"] = skipped.get("unsafe_symlink_or_escape", 0) + 1
                    continue
                if PROTECTED_NAME_RE.search(run_dir.name):
                    skipped["protected_name"] = skipped.get("protected_name", 0) + 1
                    continue
                if _is_in_use(run_dir, open_paths):
                    skipped["workspace_in_use"] = skipped.get("workspace_in_use", 0) + 1
                    continue
                try:
                    if (now - _newest_mtime(run_dir)) < min_age_seconds:
                        skipped["workspace_too_recent"] = skipped.get("workspace_too_recent", 0) + 1
                        continue
                except OSError:
                    skipped["stat_error"] = skipped.get("stat_error", 0) + 1
                    continue

                meta_path = run_dir / ".isolated-dispatch.json"
                if not meta_path.is_file():
                    skipped["missing_dispatch_meta"] = skipped.get("missing_dispatch_meta", 0) + 1
                    continue
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    skipped["corrupt_dispatch_meta"] = skipped.get("corrupt_dispatch_meta", 0) + 1
                    continue
                if not meta.get("finished"):
                    skipped["dispatch_unfinished"] = skipped.get("dispatch_unfinished", 0) + 1
                    continue

                if self._workspace_saved_probe(run_dir):
                    nbytes = _tree_bytes(run_dir)
                    if not dry_run:
                        shutil.rmtree(run_dir)
                    freed["isolated_workspaces_reclaimed"] = (
                        freed.get("isolated_workspaces_reclaimed", 0) + nbytes
                    )
                else:
                    # Preserve unpublished source tree; reclaim only regenerable build/test cache dirs inside it
                    cache_bytes = 0
                    for dp, dns, _fns in os.walk(run_dir, followlinks=False):
                        for dname in list(dns):
                            if dname in REGENERABLE_CACHE_DIRS:
                                cpath = pathlib.Path(dp) / dname
                                if not cpath.is_symlink() and not _is_in_use(cpath, open_paths):
                                    cache_bytes += _tree_bytes(cpath)
                                    if not dry_run:
                                        shutil.rmtree(cpath)
                                    dns.remove(dname)
                    if cache_bytes > 0:
                        freed["isolated_workspace_caches_reclaimed"] = (
                            freed.get("isolated_workspace_caches_reclaimed", 0) + cache_bytes
                        )
                    else:
                        skipped["workspace_unpublished_retained"] = (
                            skipped.get("workspace_unpublished_retained", 0) + 1
                        )

    def _reclaim_cli_step_logs(
        self,
        *,
        now: float,
        min_age_seconds: float,
        open_paths: set[str],
        dry_run: bool,
        freed: dict[str, int],
        skipped: dict[str, int],
    ) -> None:
        if not self._cli_brain_root.is_dir() or self._cli_brain_root.is_symlink():
            return
        for conv_dir in sorted(self._cli_brain_root.iterdir()):
            if conv_dir.is_symlink() or not conv_dir.is_dir():
                continue
            sys_gen = conv_dir / ".system_generated"
            if not sys_gen.is_dir() or sys_gen.is_symlink():
                continue
            for sub_name in ("steps", "tasks"):
                sub = sys_gen / sub_name
                if not sub.is_dir() or sub.is_symlink():
                    continue
                for dp, _dns, fns in os.walk(sub, followlinks=False):
                    for fn in fns:
                        if fn == "transcript_full.jsonl":
                            continue
                        fp = pathlib.Path(dp) / fn
                        if fp.is_symlink() or not _within_root(fp, self._cli_brain_root):
                            skipped["unsafe_symlink_or_escape"] = skipped.get("unsafe_symlink_or_escape", 0) + 1
                            continue
                        if _is_in_use(fp, open_paths):
                            skipped["cli_log_in_use"] = skipped.get("cli_log_in_use", 0) + 1
                            continue
                        try:
                            st = fp.lstat()
                            if (now - st.st_mtime) < min_age_seconds:
                                continue
                            fbytes = int(st.st_size)
                        except OSError:
                            continue
                        if not dry_run:
                            fp.unlink(missing_ok=True)
                        freed["cli_system_logs_reclaimed"] = (
                            freed.get("cli_system_logs_reclaimed", 0) + fbytes
                        )

    def _reclaim_stale_temp_artifacts(
        self,
        *,
        now: float,
        min_age_seconds: float,
        open_paths: set[str],
        dry_run: bool,
        freed: dict[str, int],
        skipped: dict[str, int],
    ) -> None:
        if not self._temp_root.is_dir() or self._temp_root.is_symlink():
            return
        for entry in sorted(self._temp_root.iterdir()):
            if entry.is_symlink() or not _within_root(entry, self._temp_root):
                skipped["unsafe_symlink_or_escape"] = skipped.get("unsafe_symlink_or_escape", 0) + 1
                continue
            if PROTECTED_NAME_RE.search(entry.name):
                skipped["protected_name"] = skipped.get("protected_name", 0) + 1
                continue
            if not RECLAIMABLE_TEMP_DIR_RE.match(entry.name):
                continue
            if _is_in_use(entry, open_paths):
                skipped["temp_artifact_in_use"] = skipped.get("temp_artifact_in_use", 0) + 1
                continue
            try:
                if (now - _newest_mtime(entry)) < min_age_seconds:
                    skipped["temp_artifact_too_recent"] = skipped.get("temp_artifact_too_recent", 0) + 1
                    continue
            except OSError:
                skipped["stat_error"] = skipped.get("stat_error", 0) + 1
                continue
            nbytes = _tree_bytes(entry)
            if not dry_run:
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
            freed["temp_artifacts_reclaimed"] = freed.get("temp_artifacts_reclaimed", 0) + nbytes

    def run_sweep(self, *, dry_run: bool = False) -> DiskEmergencySweepResult:
        before_pct = round(float(self._disk_pct_probe()), 1)
        if not self._policy.enabled:
            return DiskEmergencySweepResult(
                ok=False,
                tier=0,
                disk_used_pct_before=before_pct,
                disk_used_pct_after=before_pct,
                paused=self._pause_flag.exists(),
                resumed=False,
                notice_sent=False,
                freed_bytes_by_category={},
                skipped_by_reason={"disabled": 1},
            )

        tier = self._policy.tier_for(before_pct)
        was_paused = self._pause_flag.exists() or self._dispatch_hold.exists()
        resumed = False

        if not dry_run and before_pct < self._policy.resume_below_pct and was_paused:
            resumed = self._set_pause_flags(False)
            was_paused = False

        if not dry_run and tier == 3:
            self._set_pause_flags(True)

        freed: dict[str, int] = {}
        skipped: dict[str, int] = {}
        now = time.time()
        open_paths = self._open_paths_probe()

        if tier >= 2:
            ws_age = (
                3600.0
                if tier == 3
                else float(self._policy.stale_workspace_hours * 3600)
            )
            log_age = (
                3600.0
                if tier == 3
                else float(self._policy.stale_steplog_hours * 3600)
            )
            self._reclaim_isolated_workspaces(
                now=now,
                min_age_seconds=ws_age,
                open_paths=open_paths,
                dry_run=dry_run,
                freed=freed,
                skipped=skipped,
            )
            self._reclaim_cli_step_logs(
                now=now,
                min_age_seconds=log_age,
                open_paths=open_paths,
                dry_run=dry_run,
                freed=freed,
                skipped=skipped,
            )
            self._reclaim_stale_temp_artifacts(
                now=now,
                min_age_seconds=ws_age,
                open_paths=open_paths,
                dry_run=dry_run,
                freed=freed,
                skipped=skipped,
            )

        after_pct = round(float(self._disk_pct_probe()), 1)
        notice_sent = False

        if not dry_run:
            if after_pct < self._policy.resume_below_pct and (self._pause_flag.exists() or was_paused):
                resumed = self._set_pause_flags(False) or resumed
            elif tier == 3 or self._pause_flag.exists():
                if not self._episode_notified():
                    msg = (
                        f"Tier 3 emergency cleanup ran on the agent-host. "
                        f"Disk used {before_pct:.1f}% before, {after_pct:.1f}% after. "
                        f"Runners paused until below {self._policy.resume_below_pct:.0f}%."
                    )
                    if self._notice_sink is not None:
                        self._notice_sink(msg)
                    self._mark_episode_notified(before_pct, after_pct)
                    notice_sent = True

        paused_now = self._pause_flag.exists()
        self._append_audit(
            "disk_emergency_sweep",
            {
                "tier": tier,
                "dry_run": dry_run,
                "disk_used_pct_before": before_pct,
                "disk_used_pct_after": after_pct,
                "paused": paused_now,
                "resumed": resumed,
                "notice_sent": notice_sent,
                "freed_categories": dict(sorted(freed.items())),
            },
        )
        return DiskEmergencySweepResult(
            ok=True,
            tier=tier,
            disk_used_pct_before=before_pct,
            disk_used_pct_after=after_pct,
            paused=paused_now,
            resumed=resumed,
            notice_sent=notice_sent,
            freed_bytes_by_category=freed,
            skipped_by_reason=skipped,
        )


class DiskEmergencyActivities:
    """Temporal activity wrapper for agent-host disk emergency sweeps."""

    def __init__(self, engine: DiskEmergencyGcEngine) -> None:
        self._engine = engine

    @activity.defn(name="run_disk_emergency_sweep")
    async def run_disk_emergency_sweep(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._engine.run_sweep(dry_run=bool(payload.get("dry_run", False))).to_dict()


@workflow.defn(name="AgentHostDiskEmergencyWorkflow")
class AgentHostDiskEmergencyWorkflow:
    """Deterministic Temporal workflow orchestrating agent-host Tier 3 disk emergency GC."""

    @workflow.run
    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        retry_policy = RetryPolicy(
            initial_interval=datetime.timedelta(seconds=1),
            backoff_coefficient=2.0,
            maximum_interval=datetime.timedelta(seconds=30),
            maximum_attempts=2,
        )
        return await workflow.execute_activity(
            "run_disk_emergency_sweep",
            payload,
            start_to_close_timeout=datetime.timedelta(seconds=120),
            retry_policy=retry_policy,
        )


REQUIRED_DOSSIER_MARKERS = (
    "PLT-290",
    "95.0%",
    "93.7%",
    "90%",
    "AgentHostDiskEmergencyWorkflow",
    "isolated_workspaces_reclaimed",
    "isolated_workspace_caches_reclaimed",
    "cli_system_logs_reclaimed",
    "dispatch-hold",
    "transcript_full.jsonl",
)


def validate_disk_emergency_dossier_markdown(markdown_text: str) -> list[str]:
    """Validate canonical PLT-290 dossier completeness and strict anonymity."""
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
