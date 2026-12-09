"""Container adapter (Docker/Compose, Kubernetes): cgroup v2 memory and swap limits (falling back to /proc/meminfo when the
container has no limit), secrets mounted by the runtime under /run/secrets (or env), the container runtime restarts the service."""
from __future__ import annotations
from .linux import Linux


class Container(Linux):
    name, supervisor = "container", "container-runtime"

    def _cg(self, f):
        v = self._p(f"/sys/fs/cgroup/{f}").read_text().strip()
        return None if v == "max" else int(v)

    def resources(self) -> dict:
        r = super().resources()   # VM/node view: load and swap
        limit, cur = self._cg("memory.max"), self._cg("memory.current")
        if limit:
            r["mem_free_pct"] = max(0.0, 100.0 * (limit - cur) / limit)
        smax, scur = self._cg("memory.swap.max"), self._cg("memory.swap.current")
        if smax:
            r["swap_total_mb"], r["swap_used_mb"] = round(smax / 2 ** 20, 2), round((scur or 0) / 2 ** 20, 2)
            r["swap_free_mb"] = round(r["swap_total_mb"] - r["swap_used_mb"], 2)
        return r
