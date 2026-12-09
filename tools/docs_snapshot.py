#!/usr/bin/env python3
"""Snapshot of what the architecture docs claim about code that lives only on feature branches.

    python tools/docs_snapshot.py write      regenerate docs/architecture/branch-files.lock from the local branches
    python tools/docs_snapshot.py check      exit 1 if the lock disagrees with the commits it records

The lock records, per branch, the commit it was taken at and, for each file named in docs/architecture/inventory.yaml with
`status: branch`, the top-level classes and functions of that file. It is read with `git show` (no checkout, no worktree
is touched). Pure stdlib + PyYAML.
"""
from __future__ import annotations
import ast, json, pathlib, subprocess, sys
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
INVENTORY = ROOT / "docs/architecture/inventory.yaml"
LOCK = ROOT / "docs/architecture/branch-files.lock"


def git(*args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)


def resolve(branch: str):
    for ref in (branch, f"origin/{branch}"):
        r = git("rev-parse", "--verify", "--quiet", ref + "^{commit}")
        if r.returncode == 0:
            return r.stdout.strip()
    return None


def symbols_at(commit: str, path: str):
    r = git("show", f"{commit}:{path}")
    if r.returncode != 0:
        return None
    if not path.endswith(".py"):
        return []
    tree = ast.parse(r.stdout)
    return sorted(n.name for n in tree.body if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)))


def branch_files(inv: dict) -> dict:
    out: dict = {}
    for m in inv.get("modules", {}).values():
        if m.get("status") == "branch":
            out.setdefault(m["branch"], set()).add(m["file"])
    return out


def build(inv: dict) -> dict:
    lock: dict = {}
    for branch, files in sorted(branch_files(inv).items()):
        commit = resolve(branch)
        if commit is None:
            raise SystemExit(f"branch {branch} not found locally; cannot write the lock")
        lock[branch] = {"commit": commit, "files": {f: symbols_at(commit, f) for f in sorted(files)}}
    return lock


def load_lock() -> dict:
    return json.loads(LOCK.read_text()) if LOCK.exists() else {}


def main(argv) -> int:
    inv = yaml.safe_load(INVENTORY.read_text())
    if argv[:1] == ["write"]:
        LOCK.write_text(json.dumps(build(inv), indent=1, sort_keys=True) + "\n")
        print(f"wrote {LOCK}")
        return 0
    if argv[:1] == ["check"]:
        lock, bad = load_lock(), []
        for branch, rec in lock.items():
            for f, syms in rec["files"].items():
                if git("cat-file", "-e", rec["commit"]).returncode == 0 and symbols_at(rec["commit"], f) != syms:
                    bad.append(f"{branch}:{f}")
        print(json.dumps({"drift": bad}))
        return 1 if bad else 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
