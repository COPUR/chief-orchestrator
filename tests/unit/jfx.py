"""Shared janitor fixtures: fake filesystem trees per platform layout, a fake Docker API, fake git repos/worktrees."""
from __future__ import annotations
import copy, json, os, pathlib, subprocess, time
import yaml
from orchestrator import config as C

LAYOUTS = {   # logical var -> path relative to the fake root; darwin vs linux differ the way the real machines do
    "darwin": {"home": "Users/t", "work_root": "Users/t/grok-handover", "cache_home": "Users/t/Library/Caches",
               "logs_home": "Users/t/Library/Logs", "user_cache": "Users/t/.cache", "data_home": "Users/t/.local/share",
               "keychain_dir": "Users/t/Library/Keychains", "docker_vm_dir": "Users/t/Library/Containers/com.docker.docker/Data/vms",
               "vm_dir": "Users/t/.lima", "docker_socket": "Users/t/.docker/run/docker.sock"},
    "linux": {"home": "home/t", "work_root": "home/t/grok-handover", "cache_home": "home/t/.cache", "logs_home": "home/t/.local/state",
              "user_cache": "home/t/.cache", "data_home": "home/t/.local/share", "keychain_dir": "home/t/.local/share/keyrings",
              "docker_vm_dir": "var/lib/docker", "vm_dir": "home/t/.lima", "docker_socket": "var/run/docker.sock"},
}
OLD = time.time() - 90 * 86400


def git(d, *a):
    return subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True, text=True).stdout.strip()


def put(p, data=b"x" * 1024, age=None):
    p = pathlib.Path(p); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data if isinstance(data, bytes) else data.encode())
    if age:
        os.utime(p, (age, age))
    return p


def age_tree(p, t=OLD):
    for dp, dn, fn in os.walk(p):
        for n in fn + dn:
            os.utime(os.path.join(dp, n), (t, t), follow_symlinks=False)
    os.utime(p, (t, t))


def lifecycle(root, plat, mutate=None):
    """The REAL config/artifact-lifecycle.yaml with only the platform table re-pointed into a fake tree."""
    d = yaml.safe_load((C.ROOT / "config/artifact-lifecycle.yaml").read_text())
    d["platforms"][plat] = {k: str(root / v) for k, v in LAYOUTS[plat].items()}
    if mutate:
        mutate(d)
    f = root / f"lifecycle-{plat}.yaml"; f.write_text(yaml.safe_dump(d))
    return C.load_lifecycle(f, platform=plat, extra_vars={"orch_var": str(root / "var")})


def make_cfg(root, plat, mutate=None):
    lc = lifecycle(root, plat, mutate)
    var = root / "var"; var.mkdir(exist_ok=True)
    return {"lifecycle": lc, "paths": {"var_dir": str(var)}, "repos": [{"slug": "den", "repo": "COPUR/daily-ev-news-agent", "enabled": True}],
            "release": {"packages_dir": str(root / "var/release/packages"), "plans_dir": str(root / "var/release/plans"),
                        "var_dir": str(root / "var/release")},
            "steward": {**copy.deepcopy(C.DEFAULTS["steward"]), "audit_store": "file", "var_dir": str(var / "steward"), "queue": "steward-test"}}


class FakeDocker:
    """In-memory Docker Engine API with the same method names as janitor.docker_api.DockerAPI."""
    def __init__(self):
        self.images_, self.containers_, self.removed, self.execs, self.pruned = [], [], [], [], []
        self.build_cache = 0
        self.finished_ = {}

    def ping(self):
        return True

    def add_image(self, iid, size, labels=None, tags=None, created=0):
        self.images_.append({"Id": iid, "Size": size, "Labels": labels or {}, "RepoTags": tags or ["<none>:<none>"], "Created": created})

    def add_container(self, cid, image_id, labels=None, state="exited", name=None, created=0, size=0, mounts=None, finished=None):
        self.containers_.append({"Id": cid, "ImageID": image_id, "Labels": labels or {}, "State": state,
                                 "Names": [f"/{name or cid}"], "Created": created, "SizeRw": size, "Mounts": mounts or []})
        self.finished_[cid] = finished or "0001-01-01T00:00:00Z"

    def inspect_container(self, cid):
        return {"Id": cid, "State": {"FinishedAt": self.finished_[cid]}}

    def images(self):
        return copy.deepcopy(self.images_)

    def containers(self, all=True):
        return copy.deepcopy(self.containers_)

    def remove_image(self, iid):
        self.removed.append(("image", iid)); self.images_ = [i for i in self.images_ if i["Id"] != iid]

    def remove_container(self, cid, force=False):
        self.removed.append(("container", cid)); self.containers_ = [c for c in self.containers_ if c["Id"] != cid]

    def remove_volume(self, name):   # must never be reached: the core refuses volumes
        raise AssertionError(f"volume {name} removal reached the Docker API")

    def system_df(self):
        return {"BuildCache": [{"Size": self.build_cache, "InUse": False}], "Images": self.images(), "Volumes": []}

    def prune_build_cache(self, keep_storage):
        self.pruned.append(keep_storage); freed = max(0, self.build_cache - keep_storage); self.build_cache = min(self.build_cache, keep_storage)
        return {"SpaceReclaimed": freed}

    def exec_run(self, container, cmd):
        self.execs.append((container, list(cmd))); return {"exit": 0, "output": "Total reclaimed space: 1MB"}


def repo_with_worktree(root, name="den", branch="feature/x", remote="git@github.com:COPUR/daily-ev-news-agent.git", push=True):
    """A main clone + one linked worktree under work_root/worktrees. push=True gives it an upstream at HEAD."""
    origin = root / f"origin-{name}.git"
    if not origin.exists():
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    main = root / f"clones/{name}"
    if not main.exists():
        main.mkdir(parents=True)
        git(main, "init", "-q", "-b", "main"); git(main, "config", "user.email", "t@t"); git(main, "config", "user.name", "t")
        put(main / "README.md", "r"); git(main, "add", "-A"); git(main, "commit", "-qm", "init")
        git(main, "remote", "add", "origin", remote)                 # fetch url = the GitHub repo (owner key)
        git(main, "config", "remote.origin.pushurl", str(origin))     # pushes go to a local bare repo
        git(main, "push", "-q", "origin", "main")
    return main, origin


def add_worktree(main, wt, branch, push=True, dirty=False):
    git(main, "worktree", "add", "-q", "-b", branch, str(wt))
    put(wt / "f.txt", branch); git(wt, "add", "-A"); git(wt, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", branch)
    if push:
        git(wt, "push", "-q", "-u", "origin", branch)
    if dirty:
        put(wt / "dirty.txt", "uncommitted")
    return git(wt, "rev-parse", "HEAD")


def populate(root, c, docker):
    """A fake machine with artifacts of every stack, laid out with the platform's own path table."""
    from orchestrator.steward import labels as L
    v = c["lifecycle"]["vars"]; P = lambda k, *a: pathlib.Path(v[k], *a)
    for d in ("kaneo-pm-work", "brain", "Documents", "Desktop", "Downloads"):
        put(P("home", d, "keep.txt"))
    put(P("keychain_dir", "login.keychain-db"))
    main, _ = repo_with_worktree(root)
    wts = P("work_root", "worktrees")
    sha = add_worktree(main, wts / "den-x", "feature/x")
    for f in ("build.gradle", "package.json", "pyproject.toml"):
        put(wts / "den-x" / f, "{}")
    for d in ("build/libs/a.jar", ".gradle/x.bin", "node_modules/m/i.js", ".next/c", "dist/d.js", "coverage/lcov", ".venv/bin/p",
              "codeql-db/db", "reports/x.sbom.json"):
        put(wts / "den-x" / d)
    put(wts / "den-x/src/build/script.sh")          # a SOURCE dir called build (no gradle marker next to it): never an output
    L.write_manifest(wts / "den-x/dist", {"repo": "COPUR/daily-ev-news-agent", "branch": "feature/x", "sha": "b" * 40, "pr": 31})
    add_worktree(main, wts / "den-dirty", "feature/dirty", dirty=True)
    add_worktree(main, wts / "den-local", "feature/local", push=False)
    g = P("home", ".gradle")
    put(g / "caches/build-cache-1/old", age=OLD); age_tree(g / "caches/build-cache-1/old")
    put(g / "caches/build-cache-1/new")
    put(g / "daemon/8.10/daemon.log", age=OLD); age_tree(g / "daemon/8.10")
    for i, n in enumerate(("gradle-8.1", "gradle-8.5", "gradle-8.9", "gradle-8.10")):
        put(g / f"wrapper/dists/{n}/x"); t = OLD + i * 1000; age_tree(g / f"wrapper/dists/{n}", t)
    put(P("home", ".npm/_npx/old/x"), age=OLD); age_tree(P("home", ".npm/_npx/old"))
    put(P("user_cache", "uv/old-v1/x"), age=OLD); age_tree(P("user_cache", "uv/old-v1"))
    put(P("data_home", "codeql/codeql-bundle-v2.24.0/x")); age_tree(P("data_home", "codeql/codeql-bundle-v2.24.0"), OLD)
    put(P("data_home", "codeql/codeql-bundle-v2.25.6/x"))
    put(P("user_cache", "shift-left/osv-db/a")); put(P("work_root", "var/osv-db/a")); age_tree(P("work_root", "var/osv-db"), OLD)
    put(P("cache_home", "trivy/fanal/old"), age=OLD); age_tree(P("cache_home", "trivy/fanal"))
    put(pathlib.Path(v["orch_var"]) / "log/old.log", age=OLD); put(pathlib.Path(v["orch_var"]) / "log/new.log")
    rel = pathlib.Path(v["orch_var"]) / "release/den"
    for pid in ("den-1.0.0", "den-1.1.0", "den-1.2.0", "den-2.0.0", "den-2.1.0"):
        put(rel / f"{pid}.work/x"); put(rel / f"{pid}.verification.json", "{}")
    put(P("user_cache", "huggingface/model.bin"))
    put(P("user_cache", "mystery-tool/blob"), b"z" * (2 * 1024 * 1024))     # unknown producer
    lab = lambda **k: L.docker_labels({"repo": "COPUR/daily-ev-news-agent", "branch": "feature/x", **k}, created="t")
    docker.add_image("sha256:pr31", 100, labels=lab(sha="a" * 40, pr=31))
    docker.add_image("sha256:oldhead", 200, labels=lab(sha="c" * 40))
    docker.add_image("sha256:pkg100", 300, labels=lab(sha="d" * 40, package="den-1.0.0"))
    docker.add_image("sha256:pkg110", 300, labels=lab(sha="d" * 40, package="den-1.1.0"))
    docker.add_image("sha256:unlabelled", 900 * 1000 ** 2, tags=["<none>:<none>"])
    docker.add_image("sha256:inuse", 50, labels=lab(sha="e" * 40, pr=31))
    docker.add_container("run1", "sha256:inuse", state="running", labels={"com.docker.compose.project": "deliverable-den"})
    docker.add_container("old-stack", "sha256:x", state="exited", labels={"com.docker.compose.project": "con-mvp"}, created=OLD)
    docker.add_container("kaneo-old", "sha256:x", state="exited", labels={"com.docker.compose.project": "agent-squads"}, created=OLD)
    docker.add_container("kind-cp", "sha256:k", state="running", labels={"io.x-k8s.kind.cluster": "gate-123"})
    docker.build_cache = 3 * 1000 ** 3
    return {"main": main, "wts": wts, "sha": sha, "rel": rel}
