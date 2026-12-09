"""Step 2: tag artifacts at creation (Docker labels + a manifest file per build dir) so cleanup is precise and never guesses.

CLI for agents / CI / compose wrappers:
  python -m orchestrator.steward.labels stamp --dir build --repo COPUR/x --branch b --sha <40hex> --pr 7 [--package p] [--producer ci]
writes build/.artifact-manifest.json and prints the matching `--label k=v` flags for `docker build`."""
from __future__ import annotations
import argparse, datetime as dt, json, pathlib, re, subprocess, sys

PREFIX = "org.copur."
KEYS = ("repo", "branch", "sha", "pr", "package", "producer", "created")
MANIFEST = ".artifact-manifest.json"
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA = re.compile(r"^[0-9a-f]{7,40}$")
_SLUG = re.compile(r"(?:github\.com[:/])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")


class LabelError(ValueError):
    pass


def _now():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check(o):
    if not o.get("repo") or not _REPO.match(str(o["repo"])):
        raise LabelError("owner.repo must be owner/name")
    if o.get("sha") and not _SHA.match(str(o["sha"])):
        raise LabelError("owner.sha must be a hex git sha")
    if o.get("pr") not in (None, "") and not str(o["pr"]).isdigit():
        raise LabelError("owner.pr must be a number")


def docker_labels(owner, created=None):
    _check(owner)
    o = {**owner, "created": created or owner.get("created") or _now()}
    return {PREFIX + k: str(o[k]) for k in KEYS if o.get(k) not in (None, "")}


def build_args(owner, created=None):
    out = []
    for k, v in docker_labels(owner, created).items():
        out += ["--label", f"{k}={v}"]
    return out


def owner_from_labels(labels):
    labels = labels or {}
    if PREFIX + "repo" not in labels:
        return None
    o = {k: labels.get(PREFIX + k) for k in KEYS}
    o["pr"] = int(o["pr"]) if o.get("pr") and str(o["pr"]).isdigit() else None
    return o


def write_manifest(d, owner, created=None):
    lab = docker_labels(owner, created)
    o = owner_from_labels(lab)
    f = pathlib.Path(d) / MANIFEST
    f.write_text(json.dumps({"version": 1, "owner": o}, indent=1, sort_keys=True))
    return f


def read_manifest(d):
    f = pathlib.Path(d) / MANIFEST
    try:
        m = json.loads(f.read_text())
        return m if isinstance(m, dict) and isinstance(m.get("owner"), dict) else None
    except (OSError, ValueError):
        return None


def find_manifest(start, stop):
    """Nearest manifest from `start` up to (excluding) `stop`."""
    p, stop = pathlib.Path(start), pathlib.Path(stop)
    while p != stop and stop in p.parents:
        m = read_manifest(p)
        if m:
            return m
        p = p.parent
    return None


def repo_slug(url):
    m = _SLUG.search(url or "")
    return m.group(1) if m else None


def _git(d, *a):
    r = subprocess.run(["git", "-C", str(d), *a], capture_output=True, text=True, timeout=30)
    return r.stdout.strip() if r.returncode == 0 else None


def owner_from_git(d):
    return {"repo": repo_slug(_git(d, "remote", "get-url", "origin")), "branch": _git(d, "rev-parse", "--abbrev-ref", "HEAD"),
            "sha": _git(d, "rev-parse", "HEAD"), "pr": None, "package": None}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="orchestrator.steward.labels")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("stamp")
    for k in ("dir", "repo", "branch", "sha", "pr", "package", "producer"):
        s.add_argument(f"--{k}", default=None)
    a = ap.parse_args(argv)
    owner = {k: getattr(a, k) for k in ("repo", "branch", "sha", "pr", "package", "producer")}
    try:
        write_manifest(a.dir, owner)
        print(" ".join(build_args(owner)))
    except LabelError as e:
        print(f"label error: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":   
    sys.exit(main())
