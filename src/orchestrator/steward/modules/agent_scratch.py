"""Antigravity / agent scratch clones: ~/.gemini/antigravity*/brain/<conversation>/scratch/<clone>.
The scratch folder is where agents clone repos to work; conversation history (.system_generated, .user_uploaded, report files,
conversations/*.db) is NEVER touched (core denylist). Two modules:
  agent_scratch_outputs (auto)     git-ignored build outputs inside a clone: regenerable (npm/pip/gradle), so deleted on PR close or
                                   when idle; owner = the clone's repo + branch.
  agent_scratch_clones  (approval) the whole clone, only when clean + pushed (re-checked by the core at delete time)."""
from __future__ import annotations
import os, pathlib, time
from .. import core as K
from ._paths import DAY, PathCollector

OUTPUTS = ("node_modules", ".venv", "__pycache__", ".next", "coverage")


def _newest(paths):
    newest = 0.0
    for p in paths:
        p = pathlib.Path(p)
        if p.is_symlink() or not p.exists():
            continue
        newest = max(newest, p.lstat().st_mtime)
        if p.is_dir():
            for dp, dn, fn in os.walk(p):
                for n in dn + fn:
                    try:
                        newest = max(newest, os.lstat(os.path.join(dp, n)).st_mtime)
                    except OSError:
                        pass
    return newest


def conversation_age_days(conv, now):
    """Days since the Antigravity conversation last changed: its brain/<conv> content except scratch/, plus
    conversations/<conv>.db* and annotations/<conv>.pbtxt (the annotation records the last user view)."""
    cand = [e for e in conv.iterdir() if e.name != "scratch"] if conv.is_dir() else []
    product = conv.parent.parent                                   # <product>/brain/<conv>  ->  <product>
    cand += list((product / "conversations").glob(conv.name + ".db*"))
    cand += list((product / "annotations").glob(conv.name + ".*"))
    newest = _newest(cand)
    return (now - newest) / DAY if newest else float("inf")


def clones_under(roots, min_conversation_idle_days=0, now=None):
    """<root>/<conversation>/scratch/<clone> directories that are standalone git clones (real dirs, never symlinks).
    Conversations changed within min_conversation_idle_days are skipped entirely (an agent may still be working there)."""
    now = time.time() if now is None else now
    for root in roots:
        if not root.is_dir() or root.is_symlink():
            continue
        for conv in sorted(root.iterdir()):
            if min_conversation_idle_days and conv.is_dir() and conversation_age_days(conv, now) < min_conversation_idle_days:
                continue
            sc = conv / "scratch"
            if conv.is_symlink() or not sc.is_dir() or sc.is_symlink():
                continue
            for c in sorted(sc.iterdir()):
                if c.is_dir() and not c.is_symlink() and (c / ".git").is_dir():
                    yield c


def idle_days(clone, now, skip=(".git",)):
    """Days since anything at the clone's top level changed (an install touching node_modules/.venv counts: an agent is working)."""
    newest = clone.lstat().st_mtime
    for e in os.scandir(clone):
        if e.name not in skip:
            newest = max(newest, e.stat(follow_symlinks=False).st_mtime)
    return (now - newest) / DAY


@K.register
class AgentScratchOutputs(PathCollector):
    name = "agent_scratch_outputs"
    patterns = OUTPUTS
    reason = "regenerable dependency/build output in an agent scratch clone"

    def roots(self):
        return list(clones_under((pathlib.Path(r) for r in self.rules.get("roots", [])),
                                 self.rules.get("min_conversation_idle_days", 0), self.ctx.clock()))

    def classify_owner(self, item):
        clone = pathlib.Path(item.meta["root"])
        if clone not in self._git:
            self._git[clone] = self.ctx.git.info(clone)
        g = self._git[clone]
        return {"repo": g["repo"], "branch": g["branch"], "sha": g["sha"], "source": "git", "clone": str(clone)}

    def plan(self, event):
        t = event.type
        if t not in self.obsolete_on():
            return []
        now, min_idle = self.ctx.clock(), self.rules.get("min_idle_days", 3)
        out = []
        for it in self.discover():
            p = pathlib.Path(it.ref)
            if not self.ctx.git.is_ignored(it.meta["root"], p.relative_to(it.meta["root"])):
                continue                                   # could be tracked: never guessed
            if t in ("pr_closed", "pr_merged"):
                if not (self._repo_match(it.owner, event) and event.branch and it.owner.get("branch") == event.branch):
                    continue
            elif (now - p.lstat().st_mtime) / DAY < min_idle:
                continue
            out.append(it)
        return out


@K.register
class AgentScratchClones(K.ArtifactCollector):
    name = "agent_scratch_clones"

    def discover(self):
        out = []
        for c in clones_under((pathlib.Path(r) for r in self.rules.get("roots", [])),
                              self.rules.get("min_conversation_idle_days", 0), self.ctx.clock()):
            it = K.Item(self.name, "clone", str(c), 0, "agent scratch clone")
            it.owner = self.classify_owner(it)
            out.append(it)
        return out

    def classify_owner(self, item):
        g = self.ctx.git.info(item.ref)
        return {"repo": g["repo"], "branch": g["branch"], "sha": g["sha"], "dirty": g["dirty"], "upstream": g["upstream"],
                "ahead": g["ahead"], "source": "git"}

    def plan(self, event):
        t = event.type
        if t not in self.obsolete_on():
            return []
        now, max_idle = self.ctx.clock(), self.rules.get("max_idle_days", 14)
        out = []
        for it in self.discover():
            o = it.owner
            if o["dirty"] or not o["upstream"] or o["ahead"] != 0:
                continue                                   # the core re-checks everything again at delete time
            if t in ("pr_closed", "pr_merged"):
                if not (event.repo and o["repo"] == event.repo and event.branch and o["branch"] == event.branch):
                    continue
                it.reason = f"PR #{event.pr} {t.split('_')[1]}: clone is clean and pushed"
            elif idle_days(pathlib.Path(it.ref), now) < max_idle:
                continue
            else:
                it.reason = f"idle > {max_idle} days, clean and pushed"
            it.size = K.du(it.ref)
            out.append(it)
        return out
