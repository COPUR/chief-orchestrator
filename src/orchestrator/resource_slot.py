"""ORCH-31: Unified resource gate and shared ModelSlotLock for decision LLM and GUI text helper."""
from __future__ import annotations

import contextlib
import fcntl
import os
import pathlib


class SlotBusyError(RuntimeError):
    """Raised when the single local LLM slot lock is already held."""


class ModelSlotLock:
    """Shared POSIX non-blocking flock mutual exclusion lock across decision_llm and gui_delivery."""

    def __init__(self, lock_path: str | pathlib.Path):
        self.lock_path = pathlib.Path(os.path.expanduser(str(lock_path)))

    @contextlib.contextmanager
    def acquire(self, owner: str):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = self.lock_path.open("a+", encoding="utf-8")
        acquired = False
        try:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError as exc:
                raise SlotBusyError(f"model slot lock busy ({self.lock_path})") from exc
            fh.seek(0)
            fh.truncate()
            fh.write(owner)
            fh.flush()
            yield
        finally:
            try:
                if acquired:
                    fh.seek(0)
                    fh.truncate()
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                fh.close()


def check_shared_thresholds(probe: dict, gate_cfg: dict, *, style: str = "gui") -> tuple[bool, str]:
    """Single resource gate enforcing load1 <= 20, swap < limit, freeable >= 10 GiB, disk >= 15 GB."""
    if not probe.get("pressure_normal", False):
        return False, "memory_pressure_abnormal"

    freeable = float(probe.get("freeable_gib", probe.get("reclaimable_gib", 0.0)))
    if freeable < float(gate_cfg["min_reclaimable_gib"]):
        return False, "reclaimable_memory_low" if style == "decision" else "freeable_below_10gib"

    if "max_swap_gb" in gate_cfg:
        swap_gb = float(probe.get("swap_used_gb", float(probe.get("swap_mb", 99 * 1024.0)) / 1024.0))
        if swap_gb >= float(gate_cfg["max_swap_gb"]):
            return False, "swap_above_limit"
    else:
        swap_mb = float(probe.get("swap_mb", float(probe.get("swap_used_gb", 99.0)) * 1024.0))
        if swap_mb > float(gate_cfg["max_swap_mb"]):
            return False, "swap_above_limit"

    max_load = min(20.0, float(gate_cfg["max_load1"]))
    load1 = float(probe.get("load1", 999.0))
    load_bad = (load1 >= max_load) if style == "gui" else (load1 > max_load)
    disk_bad = float(probe.get("free_disk_gb", 0.0)) < float(gate_cfg["min_free_disk_gb"])

    # Honor whichever failing signal was explicitly measured first before failing closed on omitted keys
    checks = [
        ("load1" in probe and load_bad, "load1_above_limit"),
        ("free_disk_gb" in probe and disk_bad, "free_disk_low"),
        (disk_bad, "free_disk_low"),
        (load_bad, "load1_above_limit"),
    ]
    for failed, reason in checks:
        if failed:
            return False, reason

    return True, "ok"
