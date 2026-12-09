"""LaunchAgents for the orchestrator's Temporal workers (Ali approved exactly these, 9 Dec 2026 09:38 Dubai).

One agent per USED task queue: every enabled repo in config/orchestrator.yaml (queue chief-<slug>) plus launchd.extra_workers
(security-cve for the nightly cve-rescan). Disabled repos are reported as off and get no agent. The agents run from a dedicated,
stable runtime worktree (launchd.runtime_root), never from a worktree somebody is editing. A plist carries only the minimum
environment (PATH, PYTHONPATH, which config file, which queue, the log file); every other setting is read by config.py at
run time and secrets come from the macOS keychain at run time, never from a plist.

    python -m orchestrator.launchd install|uninstall|status|restart [--only SLUG] [--check]
"""
from __future__ import annotations
import json, os, pathlib, plistlib, subprocess, sys, time
from . import config
from .mask import mask


class Deferred(Exception):
    pass


class RuntimeNotReady(Exception):
    pass


def workers(c: dict) -> list:
    ld, out = c["launchd"], []
    for r in c["repos"]:
        out.append({"slug": r["slug"], "queue": r["queue"], "module": "orchestrator.worker", "queue_env": "CHIEF_QUEUE",
                    "enabled": bool(r["enabled"])})
    for w in ld["extra_workers"]:
        out.append({"slug": w["slug"], "queue": w["queue"], "module": w["module"], "queue_env": w["queue_env"], "enabled": True})
    for w in out:
        w["label"] = f"{ld['label_prefix']}.{w['slug']}"
        w["log"] = str(pathlib.Path(ld["log_dir"]) / f"launchd-{w['slug']}.log")
        w["plist"] = str(pathlib.Path(ld["agents_dir"]) / f"{w['label']}.plist")
    return out


def render(c: dict, w: dict) -> bytes:
    ld = c["launchd"]
    rt = ld["runtime_root"]
    env = {"PATH": ld["path"], "PYTHONPATH": f"{rt}/src", "CHIEF_CONFIG": f"{rt}/config/orchestrator.yaml",
           w["queue_env"]: w["queue"], "CHIEF_LOG_FILE": w["log"]}
    d = {
        "Label": w["label"],
        "ProgramArguments": [f"{rt}/.venv/bin/python", "-u", "-m", w["module"]],
        "WorkingDirectory": rt,
        "EnvironmentVariables": env,
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": ld["throttle_s"],
        "ProcessType": ld["process_type"],
        "LowPriorityIO": True,
        "StandardOutPath": w["log"],
        "StandardErrorPath": w["log"],
    }
    if ld["nice"]:
        d["Nice"] = ld["nice"]
    return plistlib.dumps(d)


def _guard(c):
    try:
        r = subprocess.run([c["paths"]["mac_guard"]], capture_output=True, text=True, timeout=60)
        return json.loads(r.stdout.strip().splitlines()[-1])
    except Exception as e:   # noqa: BLE001 - an unreadable guard means defer
        return {"ok": False, "reason": f"mac_guard unreadable: {e}"}


def _verify_runtime(c, rt, modules=("orchestrator.worker",)):
    py = pathlib.Path(rt) / ".venv/bin/python"
    code = "import importlib,sys\n[importlib.import_module(m) for m in sys.argv[1:]]"
    r = subprocess.run([str(py), "-c", code, *modules], cwd=rt, capture_output=True, text=True, timeout=120,
                       env={**os.environ, "PYTHONPATH": f"{rt}/src", "CHIEF_CONFIG": f"{rt}/config/orchestrator.yaml"})
    if r.returncode:
        raise RuntimeNotReady(f"runtime cannot import {list(modules)}: {mask(r.stderr.strip()[-300:])}")


def _git(rt, *a):
    return subprocess.run(["git", "-C", str(rt), *a], capture_output=True, text=True)


def runtime_sha(rt):
    r = _git(rt, "rev-parse", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else None


class Launchd:
    def __init__(self, c=None, runner=subprocess.run, uid=None, guard=None, verify_runtime=None, sleep=time.sleep):
        self.c = c or config.load()
        self.run, self.uid = runner, os.getuid() if uid is None else uid
        self.guard = guard or (lambda: _guard(self.c))
        self.verify_runtime = verify_runtime or _verify_runtime
        self.sleep = sleep
        self.ld = self.c["launchd"]

    # ---- launchctl
    def _ctl(self, *a, check=True):
        r = self.run([self.ld["launchctl"], *a], capture_output=True, text=True)
        if check and r.returncode:
            raise RuntimeError(f"launchctl {a[0]} failed ({r.returncode}): {mask((r.stderr or r.stdout or '').strip()[-300:])}")
        return r

    def _wait_unloaded(self, label, tries=60):
        """bootout is asynchronous (slow on a loaded Mac): wait until launchd really forgot the job."""
        for _ in range(tries):
            if self._print(label) is None:
                return
            self.sleep(1)
        raise RuntimeError(f"{label} is still loaded {tries}s after bootout")

    def _bootstrap(self, plist, tries=5):
        for i in range(tries):
            r = self._ctl("bootstrap", self._domain(), str(plist), check=i == tries - 1)
            if not r.returncode:
                return
            self.sleep(2)   # 5 = Input/output error: the previous instance is still being torn down

    def _domain(self):
        return f"gui/{self.uid}"

    def _print(self, label):
        r = self._ctl("print", f"{self._domain()}/{label}", check=False)
        if r.returncode:
            return None
        info = {"state": None, "pid": None, "last_exit": None}
        for ln in (r.stdout or "").splitlines():
            k, _, v = ln.strip().partition(" = ")
            if ln.startswith("\t\t"):
                continue   # nested blocks (endpoints, events...) have their own `state =` lines
            if k == "state" and info["state"] is None:
                info["state"] = v
            elif k == "pid" and v.isdigit():
                info["pid"] = int(v)
            elif k == "last exit code" and v.lstrip("-").isdigit():
                info["last_exit"] = int(v)
        return info

    # ---- helpers
    def _select(self, only=None, enabled_only=True):
        ws = [w for w in workers(self.c) if (w["enabled"] or not enabled_only)]
        if only:
            ws = [w for w in ws if w["slug"] == only]
            if not ws:
                raise ValueError(f"unknown worker {only}")
        return ws

    def _backup(self, plist: pathlib.Path):
        d = pathlib.Path(self.ld["state_dir"]) / "var/launchd-backups"
        d.mkdir(parents=True, exist_ok=True)
        stamp, n = time.strftime("%Y%m%d-%H%M%S"), 0
        while (dst := d / f"{plist.name}.{stamp}{'' if not n else f'-{n}'}").exists():
            n += 1
        dst.write_bytes(plist.read_bytes())
        return dst

    def _check_runtime(self, modules):
        rt = pathlib.Path(self.ld["runtime_root"])
        if not rt.is_dir() or _git(rt, "rev-parse", "--git-dir").returncode:
            raise RuntimeNotReady(f"runtime worktree missing or not a git worktree: {rt}")
        if not (rt / ".venv/bin/python").exists():
            raise RuntimeNotReady(f"runtime venv missing: {rt}/.venv/bin/python")
        if _git(rt, "status", "--porcelain", "--untracked-files=no").stdout.strip():
            raise RuntimeNotReady(f"runtime worktree has uncommitted changes (it must stay on a committed, tested sha): {rt}")
        self.verify_runtime(self.c, rt) if self.verify_runtime is not _verify_runtime else _verify_runtime(self.c, rt, modules)
        return rt

    def _link_state(self, rt: pathlib.Path):
        var = pathlib.Path(self.ld["state_dir"]) / "var"
        (var / "log").mkdir(parents=True, exist_ok=True)
        pathlib.Path(self.ld["log_dir"]).mkdir(parents=True, exist_ok=True)
        link = rt / "var"
        if link.is_symlink():
            if link.resolve() != var.resolve():
                link.unlink(); link.symlink_to(var)
        elif link.exists():
            raise RuntimeNotReady(f"{link} exists and is not the symlink to the shared state dir {var}")
        else:
            link.symlink_to(var)

    # ---- commands
    def install(self, only=None):
        g = self.guard()
        if not g.get("ok"):
            raise Deferred(f"mac_guard says defer: {g.get('reason')}")
        ws = self._select(only)
        rt = self._check_runtime([w["module"] for w in ws])
        self._link_state(rt)
        pathlib.Path(self.ld["agents_dir"]).mkdir(parents=True, exist_ok=True)
        out = []
        for w in ws:
            plist, new = pathlib.Path(w["plist"]), render(self.c, w)
            loaded = self._print(w["label"]) is not None
            same = plist.exists() and plist.read_bytes() == new
            if same and loaded:
                out.append({"slug": w["slug"], "label": w["label"], "action": "unchanged"}); continue
            action = "loaded"
            if not same:
                tmp = plist.with_name(f".{plist.name}.tmp")
                tmp.write_bytes(new)
                lint = self.run(["/usr/bin/plutil", "-lint", str(tmp)], capture_output=True, text=True)
                if lint.returncode:
                    tmp.unlink(missing_ok=True)
                    raise RuntimeError(f"plutil -lint failed for {w['label']}: {mask((lint.stdout or lint.stderr)[-200:])}")
                action = "installed"
                if plist.exists():
                    self._backup(plist); action = "updated"
                if loaded:
                    self._ctl("bootout", f"{self._domain()}/{w['label']}"); self._wait_unloaded(w["label"]); loaded = False
                tmp.replace(plist)
            if not loaded:
                self._bootstrap(plist)
            self._ctl("kickstart", f"{self._domain()}/{w['label']}")
            out.append({"slug": w["slug"], "label": w["label"], "action": action, "runtime_sha": runtime_sha(rt)})
        return out

    def uninstall(self, only=None):
        out = []
        for w in self._select(only, enabled_only=False):
            plist = pathlib.Path(w["plist"])
            if not plist.exists() and not w["enabled"]:
                continue
            if self._print(w["label"]) is not None:
                self._ctl("bootout", f"{self._domain()}/{w['label']}", check=False); self._wait_unloaded(w["label"])
            if plist.exists():
                self._backup(plist); plist.unlink(); act = "removed"
            else:
                act = "absent"
            out.append({"slug": w["slug"], "label": w["label"], "action": act})
        return out

    def status(self, only=None):
        rt = pathlib.Path(self.ld["runtime_root"]); sha = runtime_sha(rt) if rt.is_dir() else None
        out = []
        for w in self._select(only, enabled_only=False):
            info = self._print(w["label"])
            installed = pathlib.Path(w["plist"]).exists()
            state = (info["state"] if info else "off" if not w["enabled"] else "not-loaded" if installed else "not-installed")
            if not w["enabled"] and not info:
                state = "off"
            log = pathlib.Path(w["log"])
            out.append({"slug": w["slug"], "label": w["label"], "queue": w["queue"], "enabled": w["enabled"], "installed": installed,
                        "loaded": info is not None, "state": state, "pid": info["pid"] if info else None,
                        "last_exit": info["last_exit"] if info else None, "runtime_sha": sha,
                        "log_bytes": log.stat().st_size if log.exists() else 0})
        return out

    def restart(self, only=None):
        out = []
        for w in self._select(only):
            if not pathlib.Path(w["plist"]).exists():
                act = "not-installed"
            elif self._print(w["label"]) is None:
                self._bootstrap(w["plist"]); act = "bootstrapped"
            else:
                self._ctl("kickstart", "-k", f"{self._domain()}/{w['label']}"); act = "restarted"
            out.append({"slug": w["slug"], "label": w["label"], "action": act})
        return out


async def pollers(client, queue: str) -> dict:
    """Pollers Temporal currently sees on a task queue: {"workflow": [identity...], "activity": [identity...]}."""
    from temporalio.api.enums.v1 import TaskQueueType
    from temporalio.api.taskqueue.v1 import TaskQueue
    from temporalio.api.workflowservice.v1 import DescribeTaskQueueRequest
    out = {}
    for kind, t in (("workflow", TaskQueueType.TASK_QUEUE_TYPE_WORKFLOW), ("activity", TaskQueueType.TASK_QUEUE_TYPE_ACTIVITY)):
        r = await client.workflow_service.describe_task_queue(
            DescribeTaskQueueRequest(namespace=client.namespace, task_queue=TaskQueue(name=queue), task_queue_type=t))
        out[kind] = [p.identity for p in r.pollers]
    return out


def poller_report(c=None) -> list:
    import asyncio
    from .client import connect
    c = c or config.load()

    async def go():
        cl = await connect()
        return [{"slug": w["slug"], "queue": w["queue"], "pollers": await pollers(cl, w["queue"])} for w in workers(c) if w["enabled"]]
    return asyncio.run(go())


def main(argv=None, factory=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv.pop(0) if argv else "status"
    only = argv[argv.index("--only") + 1] if "--only" in argv else None
    if cmd == "pollers":
        res = poller_report()
        print(json.dumps(res, indent=1))
        return 0 if all(r["pollers"]["workflow"] for r in res) else 1
    if cmd not in ("install", "uninstall", "status", "restart"):
        print("usage: launchd install|uninstall|status|restart|pollers [--only SLUG] [--check]", file=sys.stderr)
        return 2
    try:
        res = getattr(factory() if factory else Launchd(), cmd)(only=only)
    except Deferred as e:
        print(json.dumps({"deferred": str(e)})); return 3
    except RuntimeNotReady as e:
        print(json.dumps({"runtime_not_ready": str(e)})); return 4
    print(json.dumps(res, indent=1))
    if cmd == "status" and "--check" in argv:
        return 0 if all(r["state"] == "running" for r in res if r["enabled"]) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
