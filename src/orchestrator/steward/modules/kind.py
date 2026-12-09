from __future__ import annotations
from .. import core as K, labels as L

LABEL = "io.x-k8s.kind.cluster"


@K.register
class Kind(K.ArtifactCollector):
    """Ephemeral kind clusters of the shift-left gate: deleted as soon as their CI job is done or their PR closes."""
    name = "kind"

    def discover(self):
        clusters = {}
        for c in self.ctx.docker.containers(all=True):
            lab = c.get("Labels") or {}
            if LABEL in lab:
                cl = clusters.setdefault(lab[LABEL], K.Item(self.name, "kind_cluster", lab[LABEL], 0, "kind cluster", owner={}))
                cl.size += int(c.get("SizeRw") or 0)
                cl.owner = L.owner_from_labels(lab) or cl.owner
                run = lab.get("org.copur.run")
                if run:
                    cl.meta["run"] = run
        return list(clusters.values())

    def classify_owner(self, item):
        return dict(item.owner)

    def plan(self, event):
        if event.type not in self.obsolete_on():
            return []
        run = str((event.data or {}).get("run_id") or "")
        out = []
        for i in self.discover():
            if event.type == "ci_job_done" and run and (i.meta.get("run") == run or i.ref.endswith(f"-{run}")):
                out.append(i)
            elif event.type == "pr_closed" and event.pr is not None and i.owner.get("pr") == event.pr and i.owner.get("repo") == event.repo:
                out.append(i)
        return out
