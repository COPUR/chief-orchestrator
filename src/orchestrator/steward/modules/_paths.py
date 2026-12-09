"""Shared helper for filesystem stacks: walk configured roots, match output dirs (with a marker file next to them so a source dir
that merely happens to be called `build` is never taken), owner from the build manifest first, then the enclosing git worktree."""
from __future__ import annotations
import fnmatch, os, pathlib, time
from .. import core as K, labels as L

DAY = 86400


def _match(name, patterns):
    return any(fnmatch.fnmatch(name, p) for p in patterns)


class PathCollector(K.ArtifactCollector):
    patterns: tuple = ()
    markers: dict = {}            # output name -> sibling files, one of which must exist (empty/absent = no marker needed)
    lockfile_outputs: tuple = ()  # outputs that go stale when the branch's lockfile changes
    reason = "build output"

    def __init__(self, rules, ctx):
        super().__init__(rules, ctx)
        self._git = {}

    # ---- discovery
    def roots(self):
        return [pathlib.Path(r) for r in self.rules.get("roots", [])]

    def _marker_ok(self, p):
        for pat, files in self.markers.items():
            if fnmatch.fnmatch(p.name, pat):
                return not files or any((p.parent / f).exists() for f in files)
        return True

    def outputs(self):
        depth = int(self.rules.get("max_depth", 6))
        for root in self.roots():
            if not root.is_dir():
                continue
            base = len(root.parts)
            for dp, dn, fn in os.walk(root):
                d = pathlib.Path(dp)
                keep = []
                for n in dn:
                    p = d / n
                    if n == ".git" or p.is_symlink():
                        continue
                    if _match(n, self.patterns) and self._marker_ok(p):
                        yield root, p
                    elif len(p.parts) - base < depth:
                        keep.append(n)
                dn[:] = keep
                for n in fn:
                    if _match(n, self.patterns) and not (d / n).is_symlink():
                        yield root, d / n

    def discover(self):
        if self.memo is not None and "discover" in self.memo:
            return [K.Item(**i.to_dict()) for i in self.memo["discover"]]
        out = []
        for root, p in self.outputs():
            it = K.Item(self.name, "path", str(p), K.du(p), self.reason, meta={"root": str(root)})
            it.owner = self.classify_owner(it)
            out.append(it)
        out += self.aged()
        if self.memo is not None:
            self.memo["discover"] = [K.Item(**i.to_dict()) for i in out]
        return out

    # ---- owner
    def _worktree_of(self, p, stop):
        q = p.parent
        while q != stop and stop in q.parents:
            if (q / ".git").exists():
                return q
            q = q.parent
        return None

    def classify_owner(self, item):
        p = pathlib.Path(item.ref)
        stop = pathlib.Path(item.meta.get("root") or "/")
        m = L.find_manifest(p if p.is_dir() else p.parent, stop) or L.find_manifest(p.parent, stop)
        if m:
            return {**m["owner"], "source": "manifest"}
        wt = self._worktree_of(p, stop)
        if wt is None:
            return {}
        if wt not in self._git:
            self._git[wt] = self.ctx.git.info(wt)
        g = self._git[wt]
        return {"repo": g["repo"], "branch": g["branch"], "sha": g["sha"], "pr": None, "source": "git", "worktree": str(wt)}

    # ---- age-based global caches (inventory_tick / safety sweep)
    def aged_specs(self):
        """[(dir, max_age_days, keep_last, glob)] for global caches; modules override."""
        return []

    def aged(self):
        out, now = [], self.ctx.clock()
        for d, max_age, keep_last, glob in self.aged_specs():
            d = pathlib.Path(d)
            if not d.is_dir() or d.is_symlink():
                continue
            kids = sorted((k for k in d.iterdir() if fnmatch.fnmatch(k.name, glob) and not k.is_symlink()),
                          key=lambda k: k.lstat().st_mtime, reverse=True)
            for i, k in enumerate(kids):
                if i < keep_last:
                    continue
                if max_age is not None and now - k.lstat().st_mtime < max_age * DAY:
                    continue
                out.append(K.Item(self.name, "path", str(k), K.du(k), f"global cache entry older than {max_age} days"
                                  if max_age is not None else f"beyond the newest {keep_last}", meta={"root": str(d), "aged": True}))
        return out

    # ---- planning
    def _repo_match(self, o, e):
        return bool(e.repo) and o.get("repo") == e.repo

    def plan(self, event):
        t = event.type
        if t not in self.obsolete_on():
            return []
        if t == "inventory_tick":
            return self.aged()
        items = [i for i in self.discover() if not i.meta.get("aged")]
        if t in ("pr_closed", "pr_merged"):
            return [i for i in items if self._repo_match(i.owner, event) and (
                (event.pr is not None and i.owner.get("pr") == event.pr) or (event.branch and i.owner.get("branch") == event.branch))]
        if t == "head_pushed":   # only manifest-stamped outputs carry the SHA they were built from: never guess from git
            return [i for i in items if i.owner.get("source") == "manifest" and self._repo_match(i.owner, event)
                    and i.owner.get("branch") == event.branch and event.sha and i.owner.get("sha") != event.sha]
        if t == "lockfile_changed":
            return [i for i in items if _match(pathlib.Path(i.ref).name, self.lockfile_outputs) and self._repo_match(i.owner, event)
                    and i.owner.get("branch") == event.branch]
        return self.plan_other(event, items)

    def plan_other(self, event, items):
        return []
