from __future__ import annotations
import pathlib
from .. import core as K
from ._paths import PathCollector


@K.register
class ScannerDb(PathCollector):
    name = "scanner_db"
    patterns = ("*.sbom.json", "sbom*.json", "*.sarif")
    reason = "scanner report / SBOM"

    def aged_specs(self):
        return [(a["path"], a.get("max_age_days", 14), 0, "*") for a in self.rules.get("aged", [])]

    def generations(self):
        """Duplicate generations of the same DB: keep only the newest copy of each group."""
        out = []
        for group in self.rules.get("generations", []):
            ps = sorted((pathlib.Path(p) for p in group if pathlib.Path(p).exists() and not pathlib.Path(p).is_symlink()),
                        key=lambda p: p.stat().st_mtime, reverse=True)
            out += [K.Item(self.name, "path", str(p), K.du(p), f"older generation of {ps[0].name} (newest: {ps[0]})",
                           meta={"generation": True}) for p in ps[1:]]
        return out

    def plan_other(self, event, items):
        return self.generations() if event.type == "scanner_db_updated" else []
