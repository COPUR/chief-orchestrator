"""macOS adapter: sysctl + memory_pressure probes (or the tuned ~/grok-handover/tools/mac_guard.sh when configured, for exact
parity), the login keychain as the secret source, launchd as the (optional, legacy) supervisor."""
from __future__ import annotations
import json, os, re
from .base import Platform, default_run


def _mb(s):
    m = re.match(r"([0-9.]+)([KMGT])?", s.strip(), re.I)
    n, u = float(m.group(1)), (m.group(2) or "M").upper()
    return n * {"K": 1 / 1024, "M": 1, "G": 1024, "T": 1024 * 1024}[u]


class Darwin(Platform):
    name, supervisor = "darwin", "launchd"

    def __init__(self, run=None, guard_script=None, limits=None):
        super().__init__(limits)
        self.run, self.guard_script = run or default_run, guard_script

    @classmethod
    def from_config(cls, c):
        p = c.get("platform") or {}
        return cls(guard_script=(c.get("paths") or {}).get("mac_guard"), limits=p.get("limits"))

    def with_runner(self, run):
        return Darwin(run=run, guard_script=self.guard_script, limits=self.limits)

    def _out(self, cmd):
        rc, out, err = self.run(cmd, timeout=30)
        if rc != 0:
            raise RuntimeError(f"{cmd[0]} failed")
        return out

    def resources(self) -> dict:
        load1 = float(re.findall(r"[0-9]+\.[0-9]+", self._out(["sysctl", "-n", "vm.loadavg"]))[0])
        mp = self._out(["memory_pressure"])
        free = float(re.search(r"System-wide memory free percentage:\s*([0-9.]+)%", mp).group(1))
        sw = self._out(["sysctl", "-n", "vm.swapusage"])
        f = {k: _mb(v) for k, v in re.findall(r"(total|used|free) = ([0-9.]+[KMGT]?)", sw)}
        return {"load1": load1, "mem_free_pct": free, "swap_used_mb": round(f.get("used", 0.0), 2),
                "swap_free_mb": round(f.get("free", 0.0), 2), "swap_total_mb": round(f.get("total", 0.0), 2)}

    def guard(self, limits=None) -> dict:
        if self.guard_script and os.path.exists(self.guard_script):
            rc, out, _ = self.run([str(self.guard_script)], timeout=60)
            try:
                return json.loads(out.strip().splitlines()[-1])
            except Exception:   # noqa: BLE001
                return {"ok": rc == 0, "reason": "unparsed"}
        return super().guard(limits)

    def secret(self, name, account=None):
        cmd = ["security", "find-generic-password", "-s", name, *(["-a", account] if account else []), "-w"]
        rc, out, _ = self.run(cmd, timeout=20)
        return out.strip() if rc == 0 and out.strip() else None
