from __future__ import annotations
import os, pathlib
from .. import core as K
from ._paths import PathCollector, DAY


@K.register
class Logs(PathCollector):
    name = "logs"
    patterns = ("*.log", "*.log.[0-9]*", "*.log.gz")
    reason = "own log file"

    def roots(self):
        return [pathlib.Path(p) for p in self.rules.get("paths", [])]

    def aged(self):
        max_age, now, out = self.rules.get("max_age_days", 14), self.ctx.clock(), []
        for root, p in self.outputs():
            if p.is_file() and now - p.lstat().st_mtime >= max_age * DAY:
                out.append(K.Item(self.name, "path", str(p), p.lstat().st_size, f"log older than {max_age} days",
                                  meta={"root": str(root), "aged": True}))
        return out
