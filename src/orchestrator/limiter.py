"""Global concurrency limiter for heavy work across all repo lanes. Capacity comes from mac_guard; slots are files
(slot-N) under a lock dir created with O_EXCL, so any worker process on the Mac shares the same bound."""
from __future__ import annotations
import os, pathlib, time


def capacity(guard, lim):
    if not guard.get("ok"):
        return 0
    if (guard.get("swap_used_mb") or 0) >= lim["swap_pressure_mb"]:
        return lim["slots_under_pressure"]
    return lim["slots_max"]


class HeavySlots:
    def __init__(self, d, stale):
        self.d = pathlib.Path(d); self.stale = stale

    def _p(self, i):
        return self.d / f"slot-{i}"

    def acquire(self, cap, owner):
        self.d.mkdir(parents=True, exist_ok=True)
        for i in range(cap):
            p = self._p(i)
            if p.exists() and time.time() - p.stat().st_mtime > self.stale:
                p.unlink(missing_ok=True)          # holder died without releasing
            try:
                fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                continue
            os.write(fd, owner.encode()); os.close(fd)
            return i
        return None

    def release(self, i):
        self._p(i).unlink(missing_ok=True)

    def touch(self, i):
        if self._p(i).exists():
            os.utime(self._p(i))

    def holders(self):
        return {int(p.name.split("-")[1]): p.read_text() for p in self.d.glob("slot-*")} if self.d.exists() else {}
