from __future__ import annotations
import datetime as dt, fnmatch
from .. import core as K

DAY = 86400


@K.register
class DockerContainers(K.ArtifactCollector):
    """Stopped containers of non-essential compose projects, stopped longer than N days. Never running ones, never volumes
    (the API call uses v=0), never essential projects (Kaneo, Temporal, runners...). A container with a volume mount is never
    planned (removing it would orphan an anonymous data volume), and age counts from when it stopped (State.FinishedAt)."""
    name = "docker_containers"

    def discover(self):
        out = []
        for c in self.ctx.docker.containers(all=True):
            it = K.Item(self.name, "container", c["Id"], int(c.get("SizeRw") or 0), "stopped container",
                        meta={"state": c.get("State"), "created": c.get("Created", 0), "name": (c.get("Names") or ["/?"])[0][1:],
                              "project": (c.get("Labels") or {}).get("com.docker.compose.project"),
                              "volumes": [m.get("Name") for m in (c.get("Mounts") or []) if m.get("Type") == "volume"]})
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
        cand = [i for i in self.discover() if i.meta["state"] in ("exited", "created", "dead") and i.meta["project"]
                and not any(fnmatch.fnmatch(i.meta["project"], e) for e in essential) and not i.meta["volumes"] and now - (i.meta["created"] or now) >= max_age]
        return [i for i in cand if now - self._stopped_at(i) >= max_age]

    def _stopped_at(self, item):
        fin = ((self.ctx.docker.inspect_container(item.ref) or {}).get("State") or {}).get("FinishedAt") or ""
        if not fin or fin.startswith("0001-"):
            return item.meta["created"]                 # never ran (state created): its creation time
        t = dt.datetime.fromisoformat(fin[:19]).replace(tzinfo=dt.timezone.utc)
        return t.timestamp()
