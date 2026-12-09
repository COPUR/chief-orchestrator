"""The ONLY platform seam the Artifact Steward uses: logical paths, disk usage and the host resource probe.

The shared platform adapter (containerization branch, docs/platform-independence.md) replaces ConfigPathTable here once it lands:
from_config() is the single swap point, nothing else in the steward knows which OS it runs on."""
from __future__ import annotations
import json, os, shutil, subprocess
from typing import Protocol


class Platform(Protocol):   # the interface the steward needs; the shared adapter must provide these three things
    name: str

    def var(self, key: str) -> str: ...

    def disk(self, path) -> dict: ...

    def guard(self) -> dict: ...


class ConfigPathTable:
    """Logical path table resolved by config.py (lifecycle.platforms.<name>), stdlib disk usage, optional host guard command."""

    def __init__(self, lc, guard_cmd=None, run=None):
        self.name, self._vars, self.guard_cmd = lc["platform"], dict(lc["vars"]), guard_cmd
        self._run = run or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=60))

    def var(self, key):
        return self._vars[key]

    def disk(self, path):
        p = str(path)
        while p and not os.path.exists(p):
            p = os.path.dirname(p)
        u = shutil.disk_usage(p or "/")
        return {"path": str(path), "total": u.total, "used": u.used, "free": u.free}

    def guard(self):
        """Host load/memory probe (mac_guard on darwin). No probe configured (e.g. in a container) = no host veto."""
        if not self.guard_cmd or not os.access(self.guard_cmd, os.X_OK):
            return {"ok": True, "reason": "no host guard on this platform"}
        p = self._run([self.guard_cmd])
        try:
            return json.loads(p.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {"ok": p.returncode == 0, "reason": "unparsed guard output"}


def from_config(c, run=None):
    guard_cmd = c.get("paths", {}).get("mac_guard") if c["lifecycle"]["platform"] == "darwin" else None
    return ConfigPathTable(c["lifecycle"], guard_cmd=guard_cmd, run=run)
