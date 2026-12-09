from __future__ import annotations
import pathlib
from .. import core as K
from ._paths import PathCollector

SUFFIXES = (".work", ".tgz", ".tar", ".build", ".oci")


@K.register
class ReleasePackage(PathCollector):
    """Build outputs of release packages (never the package records or verification evidence, which are .json)."""
    name = "release_package"
    reason = "release package build output"

    def outputs(self):
        for root in self.roots():
            if not root.is_dir():
                continue
            for p in root.rglob("*"):
                if p.suffix in SUFFIXES and not p.is_symlink() and not any(q.suffix in SUFFIXES for q in p.parents):
                    yield root, p

    def classify_owner(self, item):
        p = pathlib.Path(item.ref)
        pid = p.name[: -len(p.suffix)]
        repo = pid.rsplit("-", 1)[0] if "-" in pid else None
        return {"package": pid, "repo": repo, "source": "package-id"}

    def plan(self, event):
        if event.type not in self.obsolete_on():
            return []
        items = self.discover()
        if event.type == "package_verified":   # older packages of the repo; the core's rollback pins keep the protected ones
            return [i for i in items if i.owner.get("repo") == event.repo and i.owner.get("package") != event.package]
        if event.type == "package_rolled_back":
            return [i for i in items if event.package and i.owner.get("package") == event.package]
        return []
