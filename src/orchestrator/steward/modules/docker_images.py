from __future__ import annotations
from .. import core as K, labels as L


@K.register
class DockerImages(K.ArtifactCollector):
    """Images stamped with org.copur.* labels. Unlabelled images are never planned here (owner unknown = not guessed); they are
    reported by the inventory. Images used by any container are skipped."""
    name = "docker_images"

    def discover(self):
        out = []
        for im in self.ctx.docker.images():
            it = K.Item(self.name, "image", im["Id"], int(im.get("Size") or 0), "image", meta={"created": im.get("Created", 0),
                                                                                              "tags": im.get("RepoTags") or []})
            it.owner = self.classify_owner(it, im)
            out.append(it)
        return out

    def classify_owner(self, item, im=None):
        if im is None:
            im = next((i for i in self.ctx.docker.images() if i["Id"] == item.ref), {})
        return L.owner_from_labels(im.get("Labels") or {}) or {}

    def _in_use(self):
        return {c.get("ImageID") for c in self.ctx.docker.containers(all=True)}

    def plan(self, event):
        if event.type not in self.obsolete_on():
            return []
        used = self._in_use()
        items = [i for i in self.discover() if i.owner and i.ref not in used and i.owner.get("repo") == event.repo]
        t = event.type
        if t in ("pr_closed", "pr_merged"):
            return [i for i in items if (event.pr is not None and i.owner.get("pr") == event.pr)
                    or (event.branch and i.owner.get("branch") == event.branch and not i.owner.get("package"))]
        if t == "head_pushed":
            return [i for i in items if i.owner.get("branch") == event.branch and event.sha and i.owner.get("sha") != event.sha
                    and not i.owner.get("package")]
        if t == "package_verified":   # older package images; rollback pins (incl. the last N verified) are enforced by the core
            return [i for i in items if i.owner.get("package") and i.owner.get("package") != event.package]
        if t == "package_rolled_back":
            return [i for i in items if event.package and i.owner.get("package") == event.package]
        return []
