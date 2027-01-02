"""Tier 3 disk-emergency dispatch admission circuit-breaker and hysteresis latch (PLT-806).

Resolves the agent-host Tier 3 disk emergency (`98.2% -> 98.0%`, runners paused until `< 90%`)
feedback loop where ChiefFeed and VM dispatch continued admitting orders and spawning 400-900 MB
isolated clones even after `agent-host-gc` wrote `/var/lib/agent-host-gc/dispatch-hold` and
`/var/lib/agent-host-gc/tier3-pause`:
1. Evaluates configured Tier 3 hold marker files (`dispatch-hold`, `tier3-pause`) and optional
   live filesystem used-% hysteresis (`>= block_at_used_pct` latches hold until `< resume_below_pct`);
2. Integrates cleanly into `chief_feed.inspect_chief_board` / `inspect_chief_board_async` (pausing
   feed enqueueing with `reason="tier3_disk_emergency_hold"`), `vm_dispatch.dispatch_vm_chief_order`
   (returning non-destructive `status="disk_hold_wait"` without burning idempotency keys or
   triggering false tier-escalation rework), and `ChiefWorkflow` (deferring the card cleanly).
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import re
from typing import Any, Callable, Mapping

_EMAIL_LEAK_RE = re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|yahoo|hotmail|outlook)\.[A-Za-z]{2,}", re.I)
_SECRET_RE = re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{10,}\b|\bsk-[A-Za-z0-9]{16,}\b")


@dataclasses.dataclass(frozen=True)
class DiskAdmissionVerdict:
    admitted: bool
    reason: str
    used_pct: float | None
    resume_below_pct: float
    active_marker: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "admitted": self.admitted,
            "reason": self.reason,
            "used_pct": self.used_pct,
            "resume_below_pct": self.resume_below_pct,
            "active_marker": self.active_marker,
        }


def probe_mount_used_pct(mount_path: str = "/") -> float:
    st = os.statvfs(mount_path)
    total = int(st.f_blocks) * int(st.f_frsize)
    if total <= 0:
        return 0.0
    avail = int(st.f_bavail) * int(st.f_frsize)
    used = max(0, total - avail)
    return round((used * 100.0) / total, 1)


def _read_latch(latch_file: pathlib.Path | None) -> bool:
    if latch_file is None or not latch_file.is_file():
        return False
    try:
        data = json.loads(latch_file.read_text(encoding="utf-8"))
        return bool(data.get("latched"))
    except (OSError, ValueError):
        return False


def _write_latch(latch_file: pathlib.Path | None, *, active: bool, used_pct: float | None) -> None:
    if latch_file is None:
        return
    try:
        if active:
            latch_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = latch_file.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"latched": True, "used_pct": used_pct}, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp, latch_file)
        elif latch_file.exists():
            latch_file.unlink()
    except OSError:
        pass


def evaluate_disk_dispatch_admission(
    adm_cfg: Mapping[str, Any] | None = None,
    *,
    disk_used_pct_probe: Callable[[], float] | None = None,
) -> DiskAdmissionVerdict:
    """Evaluate whether Tier 3 disk-emergency hold markers or hysteresis block new dispatch clones."""
    from . import config as _cfg_mod

    cfg = dict(adm_cfg) if adm_cfg is not None else _cfg_mod.disk_emergency_admission_env()
    resume_below = float(cfg.get("resume_below_pct", 90.0))
    block_at = float(cfg.get("block_at_used_pct", 95.0))
    if not bool(cfg.get("enabled", True)):
        return DiskAdmissionVerdict(
            admitted=True,
            reason="disabled",
            used_pct=None,
            resume_below_pct=resume_below,
            active_marker="",
        )

    raw_latch = str(cfg.get("latch_path") or "").strip()
    latch_file = pathlib.Path(raw_latch) if raw_latch else None
    latched = _read_latch(latch_file)

    active_marker = ""
    for raw_marker in cfg.get("hold_marker_paths") or ():
        mp = pathlib.Path(str(raw_marker).strip())
        if str(raw_marker).strip() and mp.is_file():
            active_marker = mp.name
            break

    used_pct: float | None = None
    if disk_used_pct_probe is not None:
        used_pct = round(float(disk_used_pct_probe()), 1)
    elif active_marker or latched:
        try:
            used_pct = probe_mount_used_pct(str(cfg.get("mount_path") or "/"))
        except OSError:
            used_pct = None

    if active_marker:
        _write_latch(latch_file, active=True, used_pct=used_pct)
        return DiskAdmissionVerdict(
            admitted=False,
            reason="tier3_disk_emergency_hold",
            used_pct=used_pct,
            resume_below_pct=resume_below,
            active_marker=active_marker,
        )

    if used_pct is not None and used_pct >= block_at:
        _write_latch(latch_file, active=True, used_pct=used_pct)
        return DiskAdmissionVerdict(
            admitted=False,
            reason="tier3_disk_threshold_exceeded",
            used_pct=used_pct,
            resume_below_pct=resume_below,
            active_marker="",
        )

    if latched:
        if used_pct is None or used_pct >= resume_below:
            return DiskAdmissionVerdict(
                admitted=False,
                reason="tier3_disk_hysteresis_wait_below_90",
                used_pct=used_pct,
                resume_below_pct=resume_below,
                active_marker="",
            )
        _write_latch(latch_file, active=False, used_pct=used_pct)

    return DiskAdmissionVerdict(
        admitted=True,
        reason="ok",
        used_pct=used_pct,
        resume_below_pct=resume_below,
        active_marker="",
    )


REQUIRED_PLT_806_DOSSIER_MARKERS = (
    "PLT-806",
    "98.2%",
    "98.0%",
    "90%",
    "tier3_disk_emergency_hold",
    "disk_hold_wait",
    "temp_artifacts_reclaimed",
    "disk_emergency_admission_env",
    "el206",
)


def validate_disk_admission_dossier_markdown(markdown_text: str) -> list[str]:
    """Validate canonical PLT-806 dossier completeness and strict anonymity."""
    errors: list[str] = []
    for marker in REQUIRED_PLT_806_DOSSIER_MARKERS:
        if marker not in markdown_text:
            errors.append(f"missing required dossier marker: {marker}")
    if _EMAIL_LEAK_RE.search(markdown_text):
        errors.append("strict anonymity violation: personal email detected")
    if "/Users/" in markdown_text or "/home/" in markdown_text:
        errors.append("strict anonymity violation: host path detected")
    if _SECRET_RE.search(markdown_text):
        errors.append("secret leak violation: token-like pattern detected")
    return errors
