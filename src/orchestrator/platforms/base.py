"""OS-neutral part of the platform interface: the adapter base class and the one guard rule shared by every platform."""
from __future__ import annotations
import shutil, subprocess

DEFAULT_LIMITS = {"load_max": 80.0, "mem_free_min_pct": 25.0, "swap_free_min_mb": 256.0}


class PlatformError(RuntimeError):
    pass


def default_run(cmd, timeout=60, **k):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def evaluate(r: dict, limits: dict, name: str) -> dict:
    why = []
    if r["load1"] > limits["load_max"]:
        why.append(f"load1 {r['load1']:.2f} > {limits['load_max']}")
    if r["mem_free_pct"] < limits["mem_free_min_pct"]:
        why.append(f"memory free {r['mem_free_pct']:.0f}% < {limits['mem_free_min_pct']}%")
    if r.get("swap_total_mb") and r["swap_free_mb"] is not None and r["swap_free_mb"] < limits["swap_free_min_mb"]:
        why.append(f"swap free {r['swap_free_mb']:.0f}MiB < {limits['swap_free_min_mb']}MiB")
    reason = ("defer: " + "; ".join(why)) if why else \
        f"safe: load1={r['load1']:.2f} free={r['mem_free_pct']:.0f}% swap_used={r['swap_used_mb']}MiB"
    return {"ok": not why, "load1": r["load1"], "free_pct": round(r["mem_free_pct"], 1), "swap_used_mb": r["swap_used_mb"],
            "swap_free_mb": r["swap_free_mb"], "reason": reason, "platform": name}


class Platform:
    name = "base"
    supervisor = "external"

    def __init__(self, limits=None):
        self.limits = dict(DEFAULT_LIMITS, **(limits or {}))

    @classmethod
    def from_config(cls, c):
        raise NotImplementedError

    def with_runner(self, run):
        return self

    def resources(self) -> dict:
        raise NotImplementedError

    def guard(self, limits=None) -> dict:
        try:
            r = self.resources()
        except Exception as e:   # noqa: BLE001 - an unreadable probe means "do not start heavy work"
            return {"ok": False, "reason": f"probe failed: {type(e).__name__}", "platform": self.name}
        return evaluate(r, dict(self.limits, **(limits or {})), self.name)

    def disk(self, path) -> dict:
        u = shutil.disk_usage(str(path))
        return {"total": u.total, "used": u.used, "free": u.free, "pct_used": round(100.0 * u.used / u.total, 1) if u.total else 0.0}

    def secret(self, name, account=None):
        raise NotImplementedError

    def describe(self) -> dict:
        return {"platform": self.name, "supervisor": self.supervisor}

    def __repr__(self):
        return f"<{type(self).__name__} platform={self.name}>"
