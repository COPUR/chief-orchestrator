"""Artifact Steward core: one plugin interface (ArtifactCollector), a registry driven by config/artifact-lifecycle.yaml, and the
safety wrapper (denylist, symlink containment, rollback pins, clean+pushed worktrees, host guard, audit) around EVERY delete.
Modules plan; only Ops deletes, and Ops re-checks the Guard for every single item, so a module cannot bypass it."""
from __future__ import annotations
import abc, dataclasses, fnmatch, json, os, pathlib, shutil, subprocess, time
from . import audit as AU, platform as PF

EVENTS = ("pr_closed", "pr_merged", "head_pushed", "ci_job_done", "package_verified", "package_rolled_back",
          "scanner_db_updated", "lockfile_changed", "inventory_tick", "safety_sweep")
KINDS = ("path", "worktree", "clone", "image", "container", "build_cache", "dind_prune", "runner_clean", "kind_cluster", "volume")
# The ONLY command ever run inside a runner's Docker-in-Docker daemon (Ali approved per-job pruning, 9 Dec 10:17).
DIND_PRUNE = ["sh", "-c", "docker container prune -f; docker image prune -af --filter until=24h; docker builder prune -af --filter until=24h"]
# The ONLY command ever run inside a runner for _work cleanup (same as bin/runner-post-job.sh, fallback when the hook did not run).
RUNNER_CLEAN = ["sh", "-c", 'find "${RUNNER_WORKDIR:?}/_temp" -mindepth 1 -maxdepth 1 -exec rm -rf {} +']
REGISTRY: dict = {}
GIB = 1024 ** 3


def register(cls):
    REGISTRY[cls.name] = cls
    return cls


@dataclasses.dataclass(frozen=True)
class Event:
    type: str
    repo: str | None = None
    branch: str | None = None
    sha: str | None = None
    pr: int | None = None
    package: str | None = None
    data: dict = dataclasses.field(default_factory=dict, compare=False, hash=False)

    def __post_init__(self):
        if self.type not in EVENTS:
            raise ValueError(f"unknown steward event {self.type!r}")

    def to_dict(self):
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d):
        return cls(**{f.name: d.get(f.name) for f in dataclasses.fields(cls) if f.name != "data"}, data=d.get("data") or {})


@dataclasses.dataclass
class Item:
    module: str
    kind: str
    ref: str
    size: int
    reason: str
    owner: dict = dataclasses.field(default_factory=dict)
    rule: str | None = None
    meta: dict = dataclasses.field(default_factory=dict)

    def to_dict(self):
        return dataclasses.asdict(self)


def du(p):
    p = pathlib.Path(p)
    try:
        st = p.lstat()
    except OSError:
        return 0
    if not p.is_dir() or p.is_symlink():
        return st.st_size
    total = 0
    for dp, dn, fn in os.walk(p):
        for n in fn + dn:
            try:
                s = os.lstat(os.path.join(dp, n))
                total += s.st_size if not os.path.isdir(os.path.join(dp, n)) or os.path.islink(os.path.join(dp, n)) else 0
            except OSError:
                pass
    return total


class Git:
    """Read-only git facts (cross-platform: the git CLI)."""

    def _g(self, d, *a):
        r = subprocess.run(["git", "-C", str(d), *a], capture_output=True, text=True, timeout=60)
        return r.stdout.strip() if r.returncode == 0 else None

    def info(self, d):
        from .labels import repo_slug
        up = self._g(d, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
        ahead = self._g(d, "rev-list", "--count", "@{u}..HEAD") if up else None
        status = self._g(d, "status", "--porcelain", "--untracked-files=all")
        return {"repo": repo_slug(self._g(d, "remote", "get-url", "origin")), "branch": self._g(d, "rev-parse", "--abbrev-ref", "HEAD"),
                "sha": self._g(d, "rev-parse", "HEAD"), "upstream": up, "ahead": int(ahead) if ahead and ahead.isdigit() else None,
                "dirty": status is None or bool(status), "common_dir": self._g(d, "rev-parse", "--path-format=absolute", "--git-common-dir")}

    def stash_count(self, d):
        out = self._g(d, "stash", "list")
        return len(out.splitlines()) if out else 0

    def unpushed_anywhere(self, d):
        """Commits on ANY local branch that no remote has (the current branch's upstream is not enough)."""
        out = self._g(d, "log", "--branches", "--not", "--remotes", "--oneline", "-n", "1")
        return out is None or bool(out)

    def linked_worktrees(self, d):
        out = self._g(d, "worktree", "list", "--porcelain")
        return max(0, sum(1 for l in (out or "").splitlines() if l.startswith("worktree ")) - 1)

    def is_ignored(self, repo, rel):
        r = subprocess.run(["git", "-C", str(repo), "check-ignore", "-q", "--", str(rel)], capture_output=True, text=True, timeout=60)
        return r.returncode == 0

    def worktree_remove(self, path):
        common = self._g(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if not common:
            raise RuntimeError("not a git worktree")
        main = str(pathlib.Path(common).parent)
        r = subprocess.run(["git", "-C", main, "worktree", "remove", str(path)], capture_output=True, text=True, timeout=120)  # no --force
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip()[-300:])


class Context:
    def __init__(self, c, platform=None, docker=None, git=None, guard=None, clock=None):
        self.c = c
        self.platform = platform or PF.from_config(c)
        self._docker = docker
        self.git = git or Git()
        self.guard = guard or self.platform.guard
        self.clock = clock or time.time

    @property
    def docker(self):
        if self._docker is None:
            from .docker_api import DockerAPI
            self._docker = DockerAPI(self.platform.var("docker_socket"))
        return self._docker


class ArtifactCollector(abc.ABC):
    """Plugin interface. One module per stack; rules come from lifecycle.modules.<name>."""
    name = "abstract"

    def __init__(self, rules, ctx):
        self.rules, self.ctx = rules, ctx
        self.memo = None          # set to {} by Steward.handle_many so one batch of events discovers once

    def obsolete_on(self):
        return list(self.rules.get("obsolete_on", {}))

    @abc.abstractmethod
    def discover(self):
        """Every artifact of this stack currently present, as Items (size + owner)."""

    @abc.abstractmethod
    def classify_owner(self, item):
        """repo / branch / sha / pr / package of one artifact, or {} when unknown (never guessed)."""

    @abc.abstractmethod
    def plan(self, event):
        """Dry-run list of Items made obsolete by this event."""

    def delete(self, plan, ops):
        return [ops.delete(it) for it in plan]


class Registry:
    def __init__(self, lc, ctx):
        self.modules, self.unimplemented, self.report_only = {}, [], []
        from . import modules  # noqa: F401  (registers the built-in stack modules)
        for name, rules in lc["modules"].items():
            if rules["action"] == "report_only":
                self.report_only.append(name)
            elif rules.get("enabled", True) is False:
                continue
            elif name in REGISTRY:
                self.modules[name] = REGISTRY[name](rules, ctx)
            else:
                self.unimplemented.append(name)


def _within(p, root):
    return p == root or root in p.parents


class Guard:
    def __init__(self, lc, ctx, pins=()):
        self.lc, self.ctx, self.pins = lc, ctx, set(pins)
        sf = lc["safety"]
        self.deny = [pathlib.Path(p) for p in sf["denylist_paths"]]
        self.deny_real = [pathlib.Path(os.path.realpath(p)) for p in sf["denylist_paths"]]
        self.deny_names = {g.split("/")[-1] for g in sf.get("denylist_path_globs", [])}

    def roots(self, module):
        r = self.lc["modules"].get(module, {})
        out = list(r.get("roots", [])) + list(r.get("paths", []))
        for k in ("global_caches", "bundle"):
            out += [v for v in (r.get(k) or {}).values() if isinstance(v, str) and v.startswith("/")]
        return [pathlib.Path(x) for x in out]

    def _path(self, item):
        lex = pathlib.Path(os.path.abspath(item.ref))
        for d in self.deny:
            if _within(lex, d) or _within(d, lex):
                return False, f"denylist: {d}"
        if os.path.islink(lex):
            return False, "symlink item refused (never follow links)"
        real = pathlib.Path(os.path.realpath(lex))
        for d in self.deny_real:
            if _within(real, d) or _within(d, real):
                return False, f"denylist (after symlink resolution): {d}"
        if self.deny_names & set(lex.parts):
            return False, "denylist glob (database data dir or .git)"
        roots = self.roots(item.module)
        lex_ok = [r for r in roots if _within(lex, r)]
        if not lex_ok:
            return False, f"outside the configured roots of module {item.module}"
        if any(lex == r for r in roots):
            return False, "refuse to delete a configured root itself"
        if not any(_within(real, pathlib.Path(os.path.realpath(r))) for r in lex_ok):
            return False, "symlink escape: resolves outside the configured roots"
        for r in (self.ctx.c["lifecycle"]["modules"].get(item.module, {}).get("protect_paths") or []):
            if _within(lex, pathlib.Path(r)) or _within(pathlib.Path(r), lex):
                return False, f"protected path {r}"
        if lex.is_dir():
            for dp, dn, _ in os.walk(lex):
                if self.deny_names & set(dn):
                    return False, "denylist glob inside (database data dir or .git)"
        return True, "ok"

    def _worktree(self, item, event):
        lex = pathlib.Path(os.path.abspath(item.ref))
        if not any(_within(lex, r) and lex != r for r in self.roots(item.module)):
            return False, f"outside the configured roots of module {item.module}"
        for d in self.deny:
            if _within(lex, d) or _within(d, lex):
                return False, f"denylist: {d}"
        g = self.ctx.git.info(lex)
        if g["dirty"]:
            return False, "worktree has uncommitted changes"
        pushed = (g["upstream"] and g["ahead"] == 0) or (event is not None and event.sha and g["sha"] == event.sha)
        if not pushed:
            return False, "worktree has unpushed commits or no upstream"
        return True, "ok"

    def _clone(self, item):
        """A standalone agent clone (Antigravity brain/<id>/scratch/<clone>): deleted only if EVERYTHING in it is on a remote."""
        lex = pathlib.Path(os.path.abspath(item.ref))
        for d in self.deny:
            if _within(lex, d) or _within(d, lex):
                return False, f"denylist: {d}"
        if self.deny_names & set(lex.parts):
            return False, "denylist glob (history / database data dir)"
        roots = self.roots(item.module)
        if not any(_within(lex, r) and lex != r for r in roots):
            return False, f"outside the configured roots of module {item.module}"
        if os.path.islink(lex) or not lex.is_dir():
            return False, "clone must be a real directory (never a symlink)"
        if not (lex / ".git").is_dir():
            return False, "not a standalone git clone"
        if not any(_within(pathlib.Path(os.path.realpath(lex)), pathlib.Path(os.path.realpath(r))) for r in roots):
            return False, "symlink escape: resolves outside the configured roots"
        g = self.ctx.git.info(lex)
        if g["dirty"]:
            return False, "clone has uncommitted or untracked changes"
        if not g["upstream"] or g["ahead"] != 0 or self.ctx.git.unpushed_anywhere(lex):
            return False, "clone has unpushed commits or no upstream"
        if self.ctx.git.stash_count(lex):
            return False, "clone has a stash"
        if self.ctx.git.linked_worktrees(lex):
            return False, "clone has linked worktrees"
        loose = self.methodology_not_on_remote(lex)
        if loose:
            return False, f"clone holds methodology not on any remote: {loose[0]} ({len(loose)} files); back it up or skip the clone"
        return True, "ok"

    def methodology_not_on_remote(self, clone):
        """Methodology files in the clone that no remote has: untracked, ignored, or modified vs HEAD, or committed on a branch
        no remote contains. Dependency dirs are skipped (regenerable)."""
        clone = pathlib.Path(clone)
        out = []
        status = self.ctx.git._g(clone, "status", "--porcelain", "--ignored", "--untracked-files=all") or ""
        dirty = set()
        for line in status.splitlines():
            path = line[3:].strip().strip('"')
            if " -> " in path:
                path = path.split(" -> ", 1)[1]
            dirty.add(path.rstrip("/"))
        remote_trees = {}

        def on_remote(rel):
            """The file's blob at HEAD is in some remote-tracking branch's tree (one ls-tree per remote ref, cached)."""
            blob = self.ctx.git._g(clone, "rev-parse", f"HEAD:{rel}")
            if blob is None:
                return False
            if not remote_trees:
                refs = (self.ctx.git._g(clone, "for-each-ref", "--format=%(refname)", "refs/remotes") or "").split()
                for r in refs:
                    listing = self.ctx.git._g(clone, "ls-tree", "-r", r) or ""
                    remote_trees[r] = {ln.split()[2] for ln in listing.splitlines() if len(ln.split()) >= 3}
                remote_trees.setdefault("_none", set())
            return any(blob in blobs for blobs in remote_trees.values())

        for h in self.methodology_hits(clone, include_root=False):
            files = [h] if h.is_file() else [pathlib.Path(dp) / f for dp, dn, fn in os.walk(h)
                                             for f in fn if not (set(pathlib.Path(dp).relative_to(clone).parts) & (self.DEP_DIRS | {".git"}))]
            for f in files:
                rel = str(f.relative_to(clone))
                if set(pathlib.PurePosixPath(rel).parts) & (self.DEP_DIRS | {".git"}):
                    continue
                if rel in dirty or any(rel.startswith(d + "/") for d in dirty):
                    out.append(rel); continue
                if self.ctx.git._g(clone, "ls-files", "--error-unmatch", "--", rel) is None or not on_remote(rel):
                    out.append(rel)
        return out

    # ---- hard methodology protect-list (Ali, 9 Dec 12:08)
    DEP_DIRS = {"node_modules", "site-packages", ".venv", "venv"}

    def _is_protected_name(self, name, is_dir):
        sf = self.lc.get("safety", {})
        if is_dir and name.lower() in set(sf.get("protect_methodology_names") or []):
            return True
        return any(fnmatch.fnmatch(name, pat) for pat in (sf.get("protect_methodology_files") or []))

    def methodology_hits(self, root, include_root=True):
        """Protected methodology entries at/under root. A dependency dir (node_modules, site-packages, .venv) is inspected only
        one level deep: deeper matches are third-party package content, not ours."""
        root = pathlib.Path(root)
        hits = []
        if include_root and self._is_protected_name(root.name, root.is_dir()):
            hits.append(root)
        if not root.is_dir() or root.is_symlink():
            return hits
        for dp, dn, fn in os.walk(root):
            here = pathlib.Path(dp)
            dn[:] = [n for n in dn if n != ".git"]          # git metadata is never methodology
            rel = here.relative_to(root).parts
            dep_at = 0 if root.name in self.DEP_DIRS else next((i + 1 for i, p in enumerate(rel) if p in self.DEP_DIRS), None)
            if dep_at is not None and len(rel) - dep_at >= 1 and not (dep_at == 0 and len(rel) == 0):
                dn[:] = []                                   # inside a dependency dir below its own top level
                continue
            for n, is_dir in [(n, True) for n in dn] + [(n, False) for n in fn]:
                if self._is_protected_name(n, is_dir):
                    hits.append(here / n)
        return hits

    def _methodology(self, item):
        lex = pathlib.Path(os.path.abspath(item.ref))
        for anc in [lex] + list(lex.parents):
            if anc.name and self._is_protected_name(anc.name, True) and anc.is_dir() and anc.name.lower() in set(self.lc["safety"].get("protect_methodology_names") or []):
                return False, f"methodology protect-list: inside {anc}"
        hits = self.methodology_hits(lex)
        if hits:
            return False, f"methodology protect-list: contains {hits[0].name} ({len(hits)} protected entries)"
        return True, "ok"

    def check(self, item, event=None):
        if item.kind not in KINDS:
            return False, f"unknown kind {item.kind}"
        if item.kind in ("path", "worktree"):
            ok, why = self._methodology(item)
            if not ok:
                return ok, why
        if item.kind == "volume":
            return False, "Docker volumes are never deleted (denylist)"
        pkg = (item.owner or {}).get("package") or (item.meta or {}).get("package")
        if pkg and pkg in self.pins:
            return False, f"rollback-pinned package {pkg}"
        if item.kind == "path":
            return self._path(item)
        if item.kind == "worktree":
            return self._worktree(item, event)
        if item.kind == "clone":
            return self._clone(item)
        return True, "ok"


def _rm_path(p):
    p = pathlib.Path(p)
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p)      # fd-based: never follows symlinks inside the tree
    else:
        p.unlink()


class Ops:
    """The single deletion path. Every call: Guard.check -> host guard (real runs) -> execute -> audit."""

    def __init__(self, guard, audit, ctx, event, dry_run=True):
        self.g, self.audit, self.ctx, self.event, self.dry_run = guard, audit, ctx, event, dry_run
        self._host = None

    def _rec(self, action, item, outcome, detail=None):
        self.audit.append(AU.build(action, module=item.module, kind=item.kind, artifact=item.ref, size=item.size, owner=item.owner,
                                   event=self.event.type, rule=item.rule, outcome=outcome, detail=detail))

    def delete(self, item):
        if item.kind in ("path", "worktree", "clone") and not os.path.lexists(item.ref):
            return {"item": item.to_dict(), "outcome": "gone"}
        ok, why = self.g.check(item, self.event)
        if not ok:
            self._rec("refuse", item, "refused", {"why": why})
            return {"item": item.to_dict(), "outcome": "refused", "why": why}
        if self.dry_run:
            return {"item": item.to_dict(), "outcome": "dry_run"}
        if self._host is None:
            self._host = self.ctx.guard()
        if not self._host.get("ok"):
            self._rec("refuse", item, "deferred", {"why": "host guard defers", "guard": self._host.get("reason")})
            return {"item": item.to_dict(), "outcome": "deferred", "why": self._host.get("reason")}
        try:
            freed = self._exec(item)
        except Exception as e:
            self._rec("fail", item, "failed", {"error": f"{type(e).__name__}: {e}"[:300]})
            return {"item": item.to_dict(), "outcome": "failed", "why": f"{type(e).__name__}: {e}"[:300]}
        if freed is not None:
            item.size = freed
        self._rec("delete", item, "ok")
        return {"item": item.to_dict(), "outcome": "deleted"}

    def _exec(self, item):
        d = self.ctx.docker if item.kind not in ("path", "worktree", "clone") else None
        if item.kind in ("path", "clone"):
            _rm_path(item.ref)
        elif item.kind == "worktree":
            self.ctx.git.worktree_remove(item.ref)
        elif item.kind == "image":
            d.remove_image(item.ref)
        elif item.kind == "container":
            d.remove_container(item.ref, force=False)
        elif item.kind == "build_cache":
            return int(d.prune_build_cache(int(item.meta["keep_storage"])).get("SpaceReclaimed") or 0)
        elif item.kind == "dind_prune":
            r = d.exec_run(item.ref, DIND_PRUNE)
            if r.get("exit") not in (0, None):
                raise RuntimeError(f"dind prune exit {r.get('exit')}")
        elif item.kind == "runner_clean":
            r = d.exec_run(item.ref, RUNNER_CLEAN)
            if r.get("exit") not in (0, None):
                raise RuntimeError(f"runner clean exit {r.get('exit')}")
        elif item.kind == "kind_cluster":
            for c in d.containers(all=True):
                if (c.get("Labels") or {}).get("io.x-k8s.kind.cluster") == item.ref:
                    d.remove_container(c["Id"], force=True)
        return None


class Steward:
    def __init__(self, c, ctx=None, audit=None, pins=None):
        self.c, self.lc = c, c["lifecycle"]
        self.ctx = ctx or Context(c)
        self.audit = audit or AU.store(c)
        self.registry = Registry(self.lc, self.ctx)
        self.pins = set(pins if pins is not None else self._pins())
        self.var = pathlib.Path((c.get("steward") or {}).get("var_dir") or pathlib.Path(c["paths"]["var_dir"]) / "steward")

    def _pins(self):
        from . import pins as P
        return P.rollback_pins(self.c)

    def free_gib(self):
        return round(self.ctx.platform.disk(self.ctx.platform.var("work_root"))["free"] / GIB, 2)

    def handle(self, event, dry_run=True):
        guard = Guard(self.lc, self.ctx, self.pins)
        ops = Ops(guard, self.audit, self.ctx, event, dry_run)
        eff = "inventory_tick" if event.type == "safety_sweep" else event.type
        before = self.free_gib()
        rep = {"event": event.to_dict(), "dry_run": dry_run, "free_gib_before": before, "modules": {}, "refused": [],
               "awaiting_approval": [], "results": [], "deleted_bytes": 0, "planned_bytes": 0, "failures": 0}
        for name, mod in self.registry.modules.items():
            if eff not in mod.obsolete_on():
                continue
            items = mod.plan(Event.from_dict({**event.to_dict(), "type": eff}))
            for it in items:
                it.rule = it.rule or f"{name}.{eff}"
                self.audit.append(AU.build("plan", module=name, kind=it.kind, artifact=it.ref, size=it.size, owner=it.owner,
                                           event=event.type, rule=it.rule, outcome="dry_run" if dry_run else "planned", detail={"reason": it.reason}))
            ok_items = []
            for it in items:
                ok, why = guard.check(it, event)
                if ok:
                    ok_items.append(it)
                else:
                    rep["refused"].append({**it.to_dict(), "why": why})
                    self.audit.append(AU.build("refuse", module=name, kind=it.kind, artifact=it.ref, size=it.size, owner=it.owner,
                                               event=event.type, rule=it.rule, outcome="refused", detail={"why": why}))
            planned = sum(i.size for i in ok_items)
            rep["modules"][name] = {"items": len(ok_items), "bytes": planned, "action": mod.rules["action"]}
            rep["planned_bytes"] += planned
            if mod.rules["action"] == "approval":
                rep["awaiting_approval"] += [i.to_dict() for i in ok_items]
                continue
            if dry_run:
                rep["results"] += [{"item": i.to_dict(), "outcome": "dry_run"} for i in ok_items]
                continue
            res = mod.delete(ok_items, ops)
            rep["results"] += res
            rep["deleted_bytes"] += sum(r["item"]["size"] for r in res if r["outcome"] == "deleted")
            rep["failures"] += sum(1 for r in res if r["outcome"] == "failed")
        rep["free_gib_after"] = self.free_gib()
        rep["ts"] = AU.now()
        self._persist(rep)
        return rep

    def execute_approved(self, refs, actor="ali"):
        """Delete approval-gated items that a release-manager approved in the GUI. Still fully guarded and audited."""
        f = self.var / "approvals.json"
        pending = json.loads(f.read_text()) if f.exists() else []
        want = set(refs)
        ev = Event("safety_sweep", data={"approved_by": actor})
        ops = Ops(Guard(self.lc, self.ctx, self.pins), self.audit, self.ctx, ev, dry_run=False)
        done, rest = [], []
        for d in pending:
            if d["ref"] in want:
                fields = {f.name for f in dataclasses.fields(Item)}
                it = Item(**{"reason": "approved in the GUI", **{k: v for k, v in d.items() if k in fields}})
                self.audit.append(AU.build("approve", module=it.module, kind=it.kind, artifact=it.ref, size=it.size, owner=it.owner,
                                           event="approval", rule=it.rule, outcome="approved", detail={"actor": actor}))
                done.append(ops.delete(it))
            else:
                rest.append(d)
        self.var.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(rest, default=str))
        return {"executed": done, "remaining": len(rest), "deleted_bytes": sum(r["item"]["size"] for r in done if r["outcome"] == "deleted")}

    def handle_many(self, events, dry_run=True):
        """One batch (e.g. a GitHub poll): each module discovers once for the whole batch."""
        for m in self.registry.modules.values():
            m.memo = {}
        try:
            return [self.handle(e, dry_run) for e in events]
        finally:
            for m in self.registry.modules.values():
                m.memo = None

    def _persist(self, rep):
        self.var.mkdir(parents=True, exist_ok=True)
        (self.var / "last.json").write_text(json.dumps(rep, default=str))
        with open(self.var / "runs.jsonl", "a") as f:
            f.write(json.dumps({k: rep[k] for k in ("ts", "event", "dry_run", "free_gib_before", "free_gib_after", "deleted_bytes",
                                                     "planned_bytes", "failures")}, default=str) + "\n")
        if rep["awaiting_approval"]:          # upsert by ref: one event's approvals never wipe another's
            f = self.var / "approvals.json"
            cur = {d["ref"]: d for d in (json.loads(f.read_text()) if f.exists() else [])}
            cur.update({d["ref"]: d for d in rep["awaiting_approval"]})
            f.write_text(json.dumps(list(cur.values()), default=str))
