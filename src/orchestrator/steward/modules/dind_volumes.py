from __future__ import annotations
from .. import core as K


@K.register
class DindVolumes(K.ArtifactCollector):
    """Docker-in-Docker runner daemons: after a CI job, prune unused images/containers/build cache INSIDE that daemon
    (Ali approved per-job pruning, 9 Dec 10:17). The volume itself is never removed."""
    name = "dind_volumes"

    def discover(self):
        return [K.Item(self.name, "dind_prune", r["container"], 0, f"DinD daemon of runner {r['container']}", owner={"repo": r.get("repo")})
                for r in self.rules.get("runners", [])]

    def classify_owner(self, item):
        return dict(item.owner)

    def plan(self, event):
        if event.type not in self.obsolete_on():
            return []
        want = (event.data or {}).get("runner")
        return [i for i in self.discover() if (want and i.ref == want) or (not want and event.repo and i.owner.get("repo") == event.repo)]
