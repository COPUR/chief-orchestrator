from __future__ import annotations
from .. import core as K

DAY = 86400


@K.register
class DockerContainers(K.ArtifactCollector):
    """Stopped containers of non-essential compose projects, stopped longer than N days. Never running ones, never volumes
    (the API call uses v=0), never essential projects (Kaneo, Temporal, runners...)."""
    name = "docker_containers"

    def discover(self):
        out = []
        for c in self.ctx.docker.containers(all=True):
            it = K.Item(self.name, "container", c["Id"], int(c.get("SizeRw") or 0), "stopped container",
                        meta={"state": c.get("State"), "created": c.get("Created", 0), "name": (c.get("Names") or ["/?"])[0][1:],
                              "project": (c.get("Labels") or {}).get("com.docker.compose.project")})
            it.owner = self.classify_owner(it)
            out.append(it)
        return out

    def classify_owner(self, item):
        return {"project": item.meta.get("project")} if item.meta.get("project") else {}

    def plan(self, event):
        if event.type not in self.obsolete_on():
            return []
        essential = set(self.rules.get("essential_projects", []))
        max_age = self.rules.get("max_age_days", 3) * DAY
        now = self.ctx.clock()
        return [i for i in self.discover() if i.meta["state"] in ("exited", "created", "dead") and i.meta["project"]
                and i.meta["project"] not in essential and now - (i.meta["created"] or now) >= max_age]
