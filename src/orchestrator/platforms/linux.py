"""Linux host adapter: /proc probes, secrets from the environment (CHIEF_SECRET_<NAME>) or files in a secrets dir (/run/secrets
by default, e.g. mounted by systemd credentials or a vault agent), supervision by systemd or another external supervisor."""
from __future__ import annotations
import os, pathlib
from .base import Platform


class Linux(Platform):
    name, supervisor = "linux", "systemd-or-external"

    def __init__(self, root="/", env=None, secrets_dir="/run/secrets", limits=None):
        super().__init__(limits)
        self.root, self.env, self.secrets_dir = pathlib.Path(root), dict(os.environ if env is None else env), secrets_dir

    @classmethod
    def from_config(cls, c):
        p = c.get("platform") or {}
        return cls(secrets_dir=p.get("secrets_dir", "/run/secrets"), limits=p.get("limits"))

    def _p(self, rel):
        return self.root / rel.lstrip("/")

    def _meminfo(self):
        d = {}
        for ln in self._p("/proc/meminfo").read_text().splitlines():
            k, _, v = ln.partition(":")
            d[k.strip()] = int(v.split()[0]) if v.split() else 0
        return d

    def _load1(self):
        return float(self._p("/proc/loadavg").read_text().split()[0])

    def resources(self) -> dict:
        m = self._meminfo()
        st, sf = m.get("SwapTotal", 0) / 1024, m.get("SwapFree", 0) / 1024
        return {"load1": self._load1(), "mem_free_pct": 100.0 * m["MemAvailable"] / m["MemTotal"],
                "swap_used_mb": round(st - sf, 2), "swap_free_mb": round(sf, 2), "swap_total_mb": round(st, 2)}

    def secret(self, name, account=None):
        from . import env_name
        v = self.env.get(env_name(name))
        if v:
            return v
        f = self._p(self.secrets_dir) / name
        try:
            return f.read_text().strip() or None
        except OSError:
            return None
