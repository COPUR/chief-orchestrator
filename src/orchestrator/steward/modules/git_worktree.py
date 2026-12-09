from __future__ import annotations
import pathlib
from .. import core as K


@K.register
class GitWorktree(K.ArtifactCollector):
    """Linked git worktrees of agents. The core only deletes clean worktrees whose commits are on GitHub (upstream at HEAD, or HEAD
    equal to the PR head SHA GitHub reported), via `git worktree remove` without --force."""
    name = "git_worktree"

    def discover(self):
        out = []
        for root in (pathlib.Path(r) for r in self.rules.get("roots", [])):
            if not root.is_dir():
                continue
            for d in sorted(root.iterdir()):
                if d.is_dir() and not d.is_symlink() and (d / ".git").is_file():
                    it = K.Item(self.name, "worktree", str(d), 0, "agent worktree")
                    it.owner = self.classify_owner(it)
                    out.append(it)
        return out

    def classify_owner(self, item):
        g = self.ctx.git.info(item.ref)
        return {"repo": g["repo"], "branch": g["branch"], "sha": g["sha"], "pr": None, "dirty": g["dirty"],
                "upstream": g["upstream"], "ahead": g["ahead"], "source": "git"}

    def plan(self, event):
        if event.type not in ("pr_closed", "pr_merged") or event.type not in self.obsolete_on() or not event.repo or not event.branch:
            return []
        out = []
        for it in self.discover():
            if it.owner.get("repo") == event.repo and it.owner.get("branch") == event.branch:
                it.size = K.du(it.ref)
                it.reason = f"PR #{event.pr} {event.type.split('_')[1]}"
                out.append(it)
        return out
