from __future__ import annotations
import pathlib
from .. import core as K
from ._paths import PathCollector


@K.register
class Node(PathCollector):
    name = "node"
    patterns = ("node_modules", ".next", "dist", "coverage")
    markers = {"node_modules": ["package.json"], ".next": ["package.json"], "dist": ["package.json"], "coverage": ["package.json"]}
    lockfile_outputs = ("node_modules",)
    reason = "Node build output / dependencies"

    def aged_specs(self):
        g = self.rules.get("global_caches") or {}
        if not g.get("npm"):
            return []
        return [(pathlib.Path(g["npm"]) / sub, g.get("max_age_days", 30), 0, "*") for sub in ("_npx", "_logs")]
