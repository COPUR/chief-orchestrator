from __future__ import annotations
from .. import core as K
from ._paths import PathCollector


@K.register
class Python(PathCollector):
    name = "python"
    patterns = (".venv", "__pycache__", ".pytest_cache")
    lockfile_outputs = (".venv",)
    reason = "Python virtualenv / cache"

    def aged_specs(self):
        g = self.rules.get("global_caches") or {}
        return [(g["uv"], g.get("max_age_days", 30), 0, "*")] if g.get("uv") else []
