#!/usr/bin/env python3
"""Create, guard and clean up a private Git clone for each agy dispatch."""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

P = pathlib.Path
FAMILY_REPOS = {
    "PLT": ("COPUR/chief-orchestrator", "PLT/chief-orchestrator"),
    "PLT-BA": ("COPUR/chief-orchestrator", "PLT/chief-orchestrator"),
    "BDAT-BA": ("COPUR/chief-orchestrator", "PLT/chief-orchestrator"),
    "DEN": ("COPUR/daily-ev-news-agent", "DEN/daily-ev-news-agent"),
    "CON": ("COPUR/EV_PnC_Consent_decision", "CON/EV_PnC_Consent_decision"),
    "OPF": ("COPUR/OPF_Agentive_Platform_V4", "OPF/OPF_Agentive_Platform_V4"),
    "MSF": ("COPUR/MasruFi_Framework", "MSF/MasruFi_Framework"),
    "LEND": ("COPUR/enhanced-loan-management", "LEND/enhanced-loan-management"),
    "ELMS": ("COPUR/enhanced-loan-management", "LEND/enhanced-loan-management"),
    "CBDC": ("COPUR/enterprise-loan-management-system", "LEND/enterprise-loan-management-system"),
}
READ_ONLY = {
    "status", "log", "show", "diff", "rev-parse", "rev-list", "ls-files", "ls-tree", "ls-remote",
    "cat-file", "grep", "blame", "describe", "show-ref", "for-each-ref", "merge-base", "name-rev",
    "shortlog", "whatchanged", "diff-tree", "diff-index", "diff-files", "check-ignore", "check-attr",
    "check-ref-format", "count-objects", "fsck", "verify-commit", "verify-tag", "help", "version",
    "range-diff", "cherry", "show-branch",
}
EPHEMERAL_CACHE_DIRS = frozenset({
    ".pytest_cache", "__pycache__", ".venv-ci", ".mypy_cache", ".ruff_cache", "htmlcov",
})
EPHEMERAL_ARTIFACT_FILES = frozenset({
    ".coverage", ".workdir.json", "coverage.xml",
})


def strip_ephemeral_test_artifacts(repo: P) -> int:
    """Remove untracked regenerable test/cache artifacts before evaluating saved() on finished dispatches."""
    if not is_repo(repo) or repo.is_symlink():
        return 0
    tracked_proc = git(repo, "ls-files", "-z", check=False)
    tracked = {x for x in tracked_proc.stdout.split("\0") if x} if tracked_proc.returncode == 0 else set()
    reclaimed = 0
    for top, dirs, files in os.walk(repo, followlinks=False):
        if ".git" in dirs:
            dirs.remove(".git")
        rel_top = os.path.relpath(top, repo)
        rel_prefix = "" if rel_top == "." else rel_top.replace("\\", "/") + "/"
        for dname in list(dirs):
            rel_dir = rel_prefix + dname
            if dname in EPHEMERAL_CACHE_DIRS and not any(t == rel_dir or t.startswith(rel_dir + "/") for t in tracked):
                cpath = P(top) / dname
                if not cpath.is_symlink():
                    shutil.rmtree(cpath, ignore_errors=True)
                    reclaimed += 1
                dirs.remove(dname)
        for fname in files:
            rel_file = rel_prefix + fname
            is_ephemeral = (
                fname in EPHEMERAL_ARTIFACT_FILES
                or fname.startswith(".coverage.")
                or fname.endswith((".pyc", ".pyo"))
            )
            if is_ephemeral and rel_file not in tracked:
                fpath = P(top) / fname
                if not fpath.is_symlink():
                    try:
                        fpath.unlink()
                        reclaimed += 1
                    except OSError:
                        pass
    return reclaimed


def inside(path: P, parent: P) -> bool:
    path, parent = path.resolve(), parent.resolve()
    return path == parent or parent in path.parents


def real_git() -> str:
    p = os.environ.get("CHIEF_REAL_GIT") or shutil.which("git") or "/usr/bin/git"
    return p


def git(repo: P | None, *args: str, check: bool = True, timeout: int = 120, data: str | None = None):
    cmd = [real_git(), "--no-optional-locks"]
    if repo is not None:
        cmd += ["-C", str(repo)]
    cmd += list(args)
    env = dict(os.environ)
    for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        env.pop(k, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        p = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, input=data, env=env)
    except subprocess.TimeoutExpired:
        if check:
            raise RuntimeError(f"git {args[0]} timed out") from None
        return subprocess.CompletedProcess(cmd, 124, "", "timeout")
    if check and p.returncode:
        # Avoid echoing remote URLs that could contain credentials.
        detail = re.sub(r"(https?://)[^/@\s]+@", r"\1", p.stderr.strip())
        raise RuntimeError(f"git {args[0]} failed: {detail[-800:]}")
    return p


def out(repo, *args, **kw) -> str:
    return git(repo, *args, **kw).stdout.strip()


def header(text: str, name: str) -> str:
    m = re.search(r"(?im)^" + re.escape(name) + r":[ \t]*([^\r\n]*)", text)
    return m.group(1).strip().strip(chr(96)) if m else ""


def parse_branch(value: str) -> str:
    """Extract a branch name while allowing the annotations used in existing orders."""
    v = value.strip().strip(chr(96))
    if not v or v.lower() in ("none", "n/a", "-"):
        return ""
    m = re.match(r"^(?:PR\s*)?#\d+\s+branch\s+\(?([A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+)", v, re.I)
    if m:
        return m.group(1)
    m = re.match(r"^PR\s+#\d+\s+branch\s+([A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+)", v, re.I)
    if m:
        return m.group(1)
    first = v.split()[0].rstrip(",;)")
    rest = v[len(v.split()[0]):].strip()
    if first.lower() in ("branch", "new", "create", "from", "default", "detached"):
        # Prose-only instructions: use an explicitly named feature branch if present.
        m = re.search(r"\b(?:feat|feature|fix|chore|docs|test|refactor|dependabot)/[A-Za-z0-9_./-]+", v)
        return m.group(0).rstrip(".,;)") if m else ""
    if not rest or rest.startswith(("(", ";", "|", ",", "branch ", "from ", "after ", "->")):
        if re.fullmatch(r"[A-Za-z0-9_./-]+", first):
            return first
    m = re.search(r"\b(?:feat|feature|fix|chore|docs|test|refactor|dependabot)/[A-Za-z0-9_./-]+", v)
    return m.group(0).rstrip(".,;)") if m else ""


def repo_id(value: str) -> str:
    v = value.strip().rstrip("/")
    if v.endswith(".git"):
        v = v[:-4]
    v = v.replace(":", "/")
    parts = v.split("/")
    return "/".join(parts[-2:]).lower() if len(parts) >= 2 else ""


def remote(repo: P) -> tuple[str, str]:
    # The orchestrator runtime may have a bootstrap bundle as origin.
    for name in ("github", "origin"):
        p = git(repo, "config", "--get", f"remote.{name}.url", check=False)
        if p.returncode == 0 and p.stdout.strip():
            return name, p.stdout.strip()
    return "", ""


def is_repo(p: P) -> bool:
    return p.is_dir() and (p / ".git").exists()


def protected_roots(work_dir: str) -> list[str]:
    home = P.home()
    roots = [home / "agent-work", P("/opt/agent-host/chief-orch-runtime"), P("/opt/agent-host/chief-orch-live")]
    if work_dir:
        p = P(work_dir).expanduser()
        if p.exists():
            roots.append(p)
    return sorted({str(p.resolve()) for p in roots})


def find_source(fam: str, repository: str, work_dir: str) -> P | None:
    home = P.home()
    ws = home / "agent-work"
    candidates: list[P] = []
    default = FAMILY_REPOS.get(fam.upper())
    current = P(work_dir).expanduser() if work_dir else ws / fam
    if repository and default and repo_id(repository) == repo_id(default[0]):
        candidates.append(ws / default[1])
    if is_repo(current):
        candidates.append(current)
    roots = [ws / fam]
    if ws.is_dir():
        roots += [p for p in sorted(ws.iterdir()) if p.is_dir() and p != ws / fam]
    for root in roots:
        if root.is_dir():
            try:
                candidates += [p for p in sorted(root.iterdir()) if is_repo(p)]
            except OSError:
                pass
    candidates.append(P("/opt/agent-host/chief-orch-runtime"))

    seen = set()
    for c in candidates:
        key = str(c.resolve())
        if key in seen or not is_repo(c):
            continue
        seen.add(key)
        if not repository:
            if is_repo(current) and c == current:
                return c
            continue
        for name in ("origin", "github"):
            p = git(c, "config", "--get", f"remote.{name}.url", check=False)
            if p.returncode == 0 and repo_id(p.stdout.strip()) == repo_id(repository):
                return c
    return None


def write_meta(meta_path: P, meta: dict) -> None:
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")


def prepare(fam: str, order: str) -> P:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", fam):
        raise RuntimeError("invalid family for isolated dispatch")
    home = P.home()
    text = P(order).read_text(encoding="utf-8", errors="replace")
    repository = header(text, "Repository")
    branch = parse_branch(header(text, "Branch"))
    card = header(text, "Card")
    work_dir = os.environ.get("CHIEF_WORK_DIR") or str(home / "agent-work" / fam)
    if repository:
        m = re.match(r"(?:https://github\.com/|git@github\.com:)?([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?(?:[\s;,|]|$)", repository)
        if not m:
            raise RuntimeError("invalid Repository in order; refusing shared dispatch")
        repository = m.group(1)
    elif not is_repo(P(work_dir)):
        default = FAMILY_REPOS.get(fam.upper())
        if default:
            repository = default[0]

    root = P(os.environ.get("CHIEF_ISOLATED_ROOT") or home / "grok-handover" / "var" / "agy-workspaces").expanduser().resolve()
    protected = protected_roots(work_dir)
    for r in protected:
        if inside(root, P(r)):
            raise RuntimeError("isolated dispatch root is inside a shared workspace")
    family_root = root / fam
    family_root.mkdir(parents=True, exist_ok=True)

    # Reclaim older retained runs only if their work has since been published.
    for old in family_root.glob("run-*/dispatch.json"):
        try:
            d = json.loads(old.read_text())
            if d.get("finished"):
                finish(old)
        except (OSError, ValueError, RuntimeError):
            continue

    source = find_source(fam, repository, work_dir)
    run = P(tempfile.mkdtemp(prefix="run-", dir=family_root)).resolve()
    meta_path = run / "dispatch.json"
    name = repository.split("/")[-1] if repository else (source.name if source else "workspace")
    name = re.sub(r"[^A-Za-z0-9_.-]", "-", name) or "workspace"
    work = run / name
    meta = {
        "family": fam, "card": card, "order": str(P(order).resolve()), "repository": repository,
        "source": str(source.resolve()) if source else "", "workspace": str(work), "run": str(run),
        "branch": branch, "protected": protected, "initial": {}, "finished": False, "recovered": "",
    }
    write_meta(meta_path, meta)
    try:
        if source:
            git(None, "clone", "--quiet", "--local", "--no-checkout", "--", str(source), str(work), timeout=300)
            rname, url = remote(source)
            source_refs = out(source, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads", "refs/remotes")
            updates: dict[str, str] = {}
            for line in source_refs.splitlines():
                sha, ref = line.split(" ", 1)
                if ref.startswith("refs/heads/"):
                    b = ref[len("refs/heads/"):]
                    updates.setdefault("refs/remotes/origin/" + b, sha)
                elif rname and ref.startswith(f"refs/remotes/{rname}/"):
                    b = ref[len(f"refs/remotes/{rname}/"):]
                    if b != "HEAD":
                        updates["refs/remotes/origin/" + b] = sha
            # Clone itself records source local branches. Preserve only actually known branches.
            existing = out(work, "for-each-ref", "--format=%(refname)", "refs/remotes/origin")
            commands = []
            for ref in existing.splitlines():
                if ref == "refs/remotes/origin/HEAD":
                    git(work, "symbolic-ref", "--delete", ref, check=False)
            if updates:
                commands = [f"update {ref} {sha}" for ref, sha in sorted(updates.items())]
                git(work, "update-ref", "--stdin", data="\n".join(commands) + "\n")
            if url:
                git(work, "remote", "set-url", "origin", url)
            for key in ("user.name", "user.email"):
                val = git(source, "config", "--local", "--get", key, check=False)
                if val.returncode == 0 and val.stdout.strip():
                    git(work, "config", key, val.stdout.strip())
        elif repository:
            git(None, "clone", "--quiet", "--no-checkout", "--", f"https://github.com/{repository}.git", str(work), timeout=300)
            url = f"https://github.com/{repository}.git"
        else:
            work.mkdir()
            git(work, "init", "--quiet", "-b", "isolated")
            git(work, "-c", "user.name=linux-agent-host-pilot[bot]", "-c", "user.email=373034877+linux-agent-host-pilot[bot]@users.noreply.github.com",
                "commit", "--quiet", "--allow-empty", "-m", "Initialize isolated dispatch")
            url = ""

        default_branch = ""
        head_ref = git(source, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", check=False).stdout.strip() if source else ""
        if head_ref.startswith("origin/"):
            default_branch = head_ref[len("origin/"):]
        for b in [default_branch, "main", "master"]:
            if b and git(work, "show-ref", "--verify", "--quiet", "refs/remotes/origin/" + b, check=False).returncode == 0:
                default_branch = b
                break

        if branch:
            git(work, "check-ref-format", "--branch", branch)

        if url:
            wanted = [b for b in dict.fromkeys([branch, default_branch]) if b]
            # Discover the target branch on the upstream without touching the shared checkout.
            if not default_branch:
                remote_head = git(work, "ls-remote", "--symref", "origin", "HEAD", check=False, timeout=30)
                m = re.search(r"(?m)^ref: refs/heads/(\S+)\s+HEAD$", remote_head.stdout)
                if m:
                    default_branch = m.group(1)
                    wanted = list(dict.fromkeys([b for b in [branch, default_branch] if b]))
            if wanted:
                listing = git(work, "ls-remote", "--heads", "origin", *[f"refs/heads/{b}" for b in wanted], check=False, timeout=30)
                available = {line.split("\t", 1)[1] for line in listing.stdout.splitlines() if "\t" in line}
                fetch = [b for b in wanted if f"refs/heads/{b}" in available]
                if fetch:
                    f = git(work, "fetch", "--quiet", "--no-tags", "origin",
                            *[f"+refs/heads/{b}:refs/remotes/origin/{b}" for b in fetch], check=False, timeout=120)
                    if f.returncode:
                        print("isolated dispatch: upstream fetch failed; using local snapshot", file=sys.stderr)
                if listing.returncode:
                    print("isolated dispatch: upstream unavailable; using local snapshot", file=sys.stderr)

        if not url and not source:
            pass
        else:
            target = branch
            base = ""
            if branch:
                remote_sha = git(work, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}^{{commit}}", check=False).stdout.strip()
                local_sha = ""
                if source:
                    local_sha = git(source, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}", check=False).stdout.strip()
                base = remote_sha or local_sha
                # Preserve local unpublished commits when they are a fast-forward of the remote branch.
                if remote_sha and local_sha and remote_sha != local_sha:
                    if git(work, "merge-base", "--is-ancestor", remote_sha, local_sha, check=False).returncode == 0:
                        base = local_sha
            if not base and default_branch:
                base = git(work, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{default_branch}^{{commit}}", check=False).stdout.strip()
            if not base:
                base = out(work, "rev-parse", "--verify", "HEAD^{commit}")
            if not target:
                safe_card = re.sub(r"[^A-Za-z0-9_.-]+", "-", card or "dispatch").strip(".-") or "dispatch"
                target = f"agy/{safe_card}-{run.name[4:]}"
            git(work, "-c", "core.hooksPath=/dev/null", "checkout", "--quiet", "-B", target, base)
            meta["branch"] = target

        # Make unpublished work from an earlier attempt available without reusing its checkout.
        for old in sorted(family_root.glob("run-*/dispatch.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            if old == meta_path:
                continue
            try:
                d = json.loads(old.read_text())
            except (OSError, ValueError):
                continue
            same = bool(card and d.get("card") == card) or (not card and d.get("order") == meta["order"])
            if not same or not d.get("finished") or d.get("repository", "").lower() != repository.lower():
                continue
            previous = P(d["workspace"])
            if not is_repo(previous):
                continue
            recovered = "recovered-" + run.name[4:]
            f = git(work, "fetch", "--quiet", "--no-tags", str(previous), f"HEAD:refs/heads/{recovered}", check=False)
            if f.returncode == 0:
                meta["recovered"] = f"{recovered} (uncommitted files, if any, remain in {previous})"
            break

        meta["initial"] = refs(work)
        meta["initial"]["HEAD"] = out(work, "rev-parse", "HEAD")
        guard_dir = run / "bin"
        guard_dir.mkdir()
        wrapper = guard_dir / "git"
        wrapper.write_text(
            "#!" + sys.executable + "\n"
            "import os, sys\n"
            "os.execv(sys.executable, [sys.executable, " + repr(str(P(__file__).resolve())) + ", 'git-guard', "
            + repr(str(meta_path)) + "] + sys.argv[1:])\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        meta["real_git"] = str(P(real_git()).resolve())
        meta["default_branch"] = default_branch
        write_meta(meta_path, meta)
        guard(meta_path)
        return meta_path
    except Exception:
        shutil.rmtree(run, ignore_errors=True)
        raise


def refs(repo: P) -> dict[str, str]:
    result = {}
    for line in out(repo, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads").splitlines():
        sha, ref = line.split(" ", 1)
        result[ref] = sha
    return result


def guard(meta_path: P) -> None:
    meta = json.loads(meta_path.read_text())
    run, work = P(meta["run"]).resolve(), P(meta["workspace"]).resolve()
    if not work.is_dir() or not inside(work, run) or work == run:
        raise RuntimeError("dispatch workspace is missing or outside its private run directory")
    for r in meta["protected"]:
        if inside(work, P(r)):
            raise RuntimeError("refusing dispatch in a shared checkout")
    top = P(out(work, "rev-parse", "--show-toplevel")).resolve()
    common = P(out(work, "rev-parse", "--git-common-dir"))
    if not common.is_absolute():
        common = work / common
    if top != work or not inside(common.resolve(), run):
        raise RuntimeError("refusing dispatch: workspace is not an independent Git clone")


def split_global(args: list[str], cwd: P):
    i = 0
    git_dir = os.environ.get("GIT_DIR", "")
    work_tree = os.environ.get("GIT_WORK_TREE", "")
    while i < len(args):
        a = args[i]
        if a == "-C" and i + 1 < len(args):
            cwd = cwd / P(os.path.expanduser(args[i + 1]))
            i += 2
        elif a in ("-c", "--namespace", "--config-env", "--attr-source") and i + 1 < len(args):
            i += 2
        elif a in ("--git-dir", "--work-tree") and i + 1 < len(args):
            if a == "--git-dir":
                git_dir = args[i + 1]
            else:
                work_tree = args[i + 1]
            i += 2
        elif a.startswith("--git-dir="):
            git_dir = a.split("=", 1)[1]
            i += 1
        elif a.startswith("--work-tree="):
            work_tree = a.split("=", 1)[1]
            i += 1
        elif a.startswith("-"):
            i += 1
        else:
            break
    locations = []
    for value in (git_dir, work_tree):
        if value:
            p = P(os.path.expanduser(value))
            locations.append((p if p.is_absolute() else cwd / p).resolve())
    if not locations:
        locations.append(cwd.resolve())
    return i, locations


def readonly_command(cmd: str, rest: list[str]) -> bool:
    if cmd in READ_ONLY or cmd in ("",):
        return True
    if cmd == "branch":
        return not rest or all(a in ("--show-current", "--list", "-l", "-a", "-r", "-v", "-vv", "--all", "--remotes", "--verbose") for a in rest)
    if cmd == "tag":
        return not rest or rest[0] in ("-l", "--list")
    if cmd == "remote":
        return not rest or rest[0] in ("-v", "--verbose", "get-url", "show")
    if cmd == "stash":
        return bool(rest) and rest[0] in ("list", "show")
    if cmd == "worktree":
        return bool(rest) and rest[0] == "list"
    if cmd == "config":
        if any(a in ("--get", "--get-all", "--get-regexp", "--list", "-l") for a in rest):
            return not any(a in ("--add", "--unset", "--unset-all", "--replace-all") for a in rest)
        positional = [a for a in rest if not a.startswith("-")]
        return len(positional) == 1 and not any(a in ("--unset", "--unset-all", "--edit", "-e", "--rename-section", "--remove-section") for a in rest)
    return False


def git_guard(meta_path: P, args: list[str]) -> None:
    meta = json.loads(meta_path.read_text())
    run = P(meta["run"]).resolve()
    i, locations = split_global(args, P.cwd())
    cmd = args[i] if i < len(args) else ""
    rest = args[i + 1:]
    allowed_read = readonly_command(cmd, rest)

    def protected(p: P) -> bool:
        p = p.resolve()
        if inside(p, run):
            return False
        return any(inside(p, P(r)) for r in meta["protected"])

    deny = False
    if cmd == "clone":
        positional = []
        skip = False
        for a in rest:
            if skip:
                skip = False
                continue
            if a in ("-b", "--branch", "-o", "--origin", "--depth", "--reference", "--reference-if-able", "-c", "--config", "--separate-git-dir", "--template", "-u", "--upload-pack", "--filter"):
                skip = True
            elif a == "--":
                continue
            elif not a.startswith("-"):
                positional.append(a)
        if positional:
            dest = positional[1] if len(positional) > 1 else P(positional[0].rstrip("/")).name.removesuffix(".git")
            deny = protected(locations[0] / os.path.expanduser(dest))
    elif not allowed_read:
        deny = any(protected(p) for p in locations)

    if deny:
        print(
            f"refusing git {cmd}: shared checkouts are read-only for agent dispatches; "
            f"use the isolated workspace {meta['workspace']}",
            file=sys.stderr,
        )
        raise SystemExit(2)
    os.execv(meta["real_git"], [meta["real_git"], *args])


def saved(repo: P, initial: dict[str, str]) -> bool:
    status = git(repo, "status", "--porcelain", "--untracked-files=all", check=False)
    if status.returncode or status.stdout.strip():
        return False
    if out(repo, "stash", "list"):
        return False
    wt = out(repo, "worktree", "list", "--porcelain")
    if sum(1 for line in wt.splitlines() if line.startswith("worktree ")) > 1:
        return False
    current = refs(repo)
    current["HEAD"] = out(repo, "rev-parse", "HEAD")
    known = set(initial.values())
    for sha in set(current.values()):
        if sha in known:
            continue
        # Durable if reachable from any remote-tracking ref or an initial source commit.
        remote_refs = [x for x in out(repo, "for-each-ref", "--format=%(refname)", "refs/remotes").splitlines() if x]
        args = ["rev-list", "-n", "1", sha, "--not", *remote_refs, *sorted(known)]
        if out(repo, *args):
            return False
    return True


def finish(meta_path: P) -> bool:
    if not meta_path.exists():
        return True
    meta = json.loads(meta_path.read_text())
    run, work = P(meta["run"]).resolve(), P(meta["workspace"]).resolve()
    meta["finished"] = True
    write_meta(meta_path, meta)
    removable = work.is_dir()
    if removable:
        try:
            strip_ephemeral_test_artifacts(work)
            removable = saved(work, meta.get("initial", {}))
            # Preserve additional repositories created by the agent alongside the primary clone.
            primary_saved = removable
            for top, dirs, files in os.walk(run):
                p = P(top)
                if p == run / "bin":
                    dirs[:] = []
                    continue
                if ".git" in dirs or ".git" in files:
                    if ".git" in dirs:
                        dirs.remove(".git")
                    if p != work:
                        strip_ephemeral_test_artifacts(p)
                        removable = saved(p, {}) and removable
                    dirs[:] = [d for d in dirs if d not in ("node_modules", ".venv", "build", "target", "dist")]
            removable = removable and primary_saved
        except (OSError, RuntimeError):
            removable = False
    if removable:
        shutil.rmtree(run)
        return True
    return False


def main() -> int:
    action = sys.argv[1]
    try:
        if action == "prepare":
            os.environ["CHIEF_REAL_GIT"] = real_git()
            print(prepare(sys.argv[2], sys.argv[3]))
        elif action == "guard":
            guard(P(sys.argv[2]))
        elif action == "get":
            d = json.loads(P(sys.argv[2]).read_text())
            print(d.get(sys.argv[3], ""))
        elif action == "finish":
            if not finish(P(sys.argv[2])):
                print(f"isolated dispatch: retained unpublished work at {json.loads(P(sys.argv[2]).read_text())['workspace']}", file=sys.stderr)
        elif action == "git-guard":
            git_guard(P(sys.argv[2]), sys.argv[3:])
        else:
            raise RuntimeError("unknown action")
    except (RuntimeError, OSError, ValueError, KeyError) as e:
        print(f"isolated dispatch refused: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
