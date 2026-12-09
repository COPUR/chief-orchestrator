"""Agent tool caches: Hermes package-manager caches (auto, age based), Antigravity browser-profile caches and recordings (approval:
the profile also holds logins, which the core denylist protects), Vagrant boxes (approval: user-chosen VM images)."""
from __future__ import annotations
import json, pathlib, re
from .. import core as K
from ._paths import DAY, PathCollector


@K.register
class ToolCaches(PathCollector):
    """Package-manager caches of agent tools (e.g. ~/.hermes/cache/pnpm, uv): re-downloaded on demand, deleted when untouched."""
    name = "tool_caches"

    def aged_specs(self):
        return [(c["path"], c.get("max_age_days", 30), 0, "*") for c in self.rules.get("caches", [])]


@K.register
class AgentBrowserCache(K.ArtifactCollector):
    """Chromium component/model caches and screen recordings of the Antigravity browser agent. Idle targets only; the logged-in
    profile (Default) is on the core denylist. Approval-only: Ali sees the sizes first."""
    name = "agent_browser_cache"

    def discover(self):
        now = self.ctx.clock()
        out = []
        for t in self.rules.get("targets", []):
            p = pathlib.Path(t)
            if p.is_dir() and not p.is_symlink():
                it = K.Item(self.name, "path", str(p), 0, "browser agent cache", meta={"idle_days": (now - p.lstat().st_mtime) / DAY})
                out.append(it)
        return out

    def classify_owner(self, item):
        return {}

    def plan(self, event):
        if event.type not in self.obsolete_on():
            return []
        out = []
        for it in self.discover():
            if it.meta["idle_days"] >= self.rules.get("min_idle_days", 30):
                it.size = K.du(it.ref)
                it.reason = f"idle {int(it.meta['idle_days'])} days; re-downloaded/recreated on demand"
                out.append(it)
        return out


@K.register
class VagrantBoxes(K.ArtifactCollector):
    """~/.vagrant.d/boxes: boxes no live Vagrant project uses. A box is 'in use' only when the machine index points at a
    Vagrantfile that still exists; stale index entries do not keep a box. Approval-only (user-chosen VM images)."""
    name = "vagrant_boxes"

    BOX_RE = re.compile(r"""vm\.box\s*=\s*["']([^"']+)["']""")

    def _vagrantfile_boxes(self):
        """Boxes named by Vagrantfiles on disk (config.vm.box = "..."), even if the machine index lost the machine."""
        found = set()
        for vf in self.rules.get("vagrantfiles", []):
            p = pathlib.Path(vf)
            try:
                found |= set(self.BOX_RE.findall(p.read_text(errors="replace")))
            except OSError:
                pass
        return found

    def _in_use(self):
        idx = pathlib.Path(self.rules.get("machine_index", ""))
        try:
            machines = json.loads(idx.read_text()).get("machines", {})
        except (OSError, ValueError):
            return {}, {}
        live, stale = set(), {}
        for m in machines.values():
            box = ((m.get("extra_data") or {}).get("box") or {}).get("name")
            vf = pathlib.Path(m.get("vagrantfile_path") or "/nonexistent")
            if not box:
                continue
            if any((vf / n).exists() for n in ("Vagrantfile", "vagrantfile")):
                live.add(box)
            else:
                stale[box] = str(vf)
        return live, stale

    def discover(self):
        out = []
        for root in (pathlib.Path(r) for r in self.rules.get("roots", [])):
            if root.is_dir() and not root.is_symlink():
                for b in sorted(root.iterdir()):
                    if b.is_dir() and not b.is_symlink():
                        out.append(K.Item(self.name, "path", str(b), 0, "vagrant box", meta={"box": b.name.replace("-VAGRANTSLASH-", "/")}))
        return out

    def classify_owner(self, item):
        return {}

    def plan(self, event):
        if event.type not in self.obsolete_on():
            return []
        live, stale = self._in_use()
        live |= self._vagrantfile_boxes()
        out = []
        for it in self.discover():
            box = it.meta["box"]
            if box in live:
                continue
            it.reason = (f"only a stale machine-index entry references it (no Vagrantfile at {stale[box]})" if box in stale
                         else "no machine references this box; re-downloadable from Vagrant Cloud")
            it.size = K.du(it.ref)
            out.append(it)
        return out
