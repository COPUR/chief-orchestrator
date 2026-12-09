from __future__ import annotations
from .. import core as K

GB = 1000 ** 3


@K.register
class BuildxCache(K.ArtifactCollector):
    name = "buildx_cache"

    def _total(self):
        return sum(int(b.get("Size") or 0) for b in (self.ctx.docker.system_df().get("BuildCache") or []) if not b.get("InUse"))

    def discover(self):
        return [K.Item(self.name, "build_cache", "buildkit", self._total(), "BuildKit cache", owner={})]

    def classify_owner(self, item):
        return {}

    def plan(self, event):
        if event.type not in self.obsolete_on():
            return []
        cap = int(float(self.rules.get("cap_gb", 2)) * GB)
        total = self._total()
        if total <= cap:
            return []
        return [K.Item(self.name, "build_cache", "buildkit", total - cap, f"build cache {total} B over cap {cap} B",
                       meta={"keep_storage": cap})]
