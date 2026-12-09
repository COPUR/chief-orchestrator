"""Event sources (free-only, webhook-free): GitHub PR polling (gh, read-only), the release event log, a spool dir written by the
runner post-job hook, and scanner-DB file changes. Each poll returns steward Events; state lives under var/steward/."""
from __future__ import annotations
import json, os, pathlib, subprocess
from . import core as K
from ..mask import mask

PR_FIELDS = "number,state,headRefName,headRefOid,mergedAt"


def _load(f):
    try:
        return json.loads(pathlib.Path(f).read_text())
    except (OSError, ValueError):
        return {}


def _save(f, d):
    pathlib.Path(f).parent.mkdir(parents=True, exist_ok=True)
    tmp = pathlib.Path(str(f) + ".tmp"); tmp.write_text(json.dumps(d)); tmp.replace(f)


def gh_fetch(repo, limit=50, run=None):
    """Read-only `gh pr list`; the token comes from the environment / gh login, never from argv."""
    run = run or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=dict(os.environ)))
    p = run(["gh", "pr", "list", "-R", repo, "--state", "all", "--limit", str(limit), "--json", PR_FIELDS])
    if p.returncode != 0:
        raise RuntimeError(f"gh pr list {repo}: {mask(p.stderr.strip()[-200:])}")
    return json.loads(p.stdout or "[]")


class GitHubPoller:
    def __init__(self, state_file, repos, fetch=gh_fetch):
        self.f, self.repos, self.fetch = state_file, list(dict.fromkeys(repos)), fetch

    def poll(self):
        st, out, errors = _load(self.f), [], []
        for repo in self.repos:
            try:
                prs = self.fetch(repo)
            except Exception as e:     # one unreachable repo must not stop the others
                errors.append(f"{repo}: {type(e).__name__}"); continue
            seen = st.setdefault(repo, {})
            for pr in prs:
                key, prev = str(pr["number"]), seen.get(str(pr["number"]))
                state = "MERGED" if pr.get("mergedAt") or pr.get("state") == "MERGED" else pr.get("state")
                cur = {"state": state, "head": pr.get("headRefOid")}
                ev = dict(repo=repo, branch=pr.get("headRefName"), sha=pr.get("headRefOid"), pr=pr["number"])
                if state in ("MERGED", "CLOSED") and (prev is None or prev["state"] != state):
                    out.append(K.Event("pr_merged" if state == "MERGED" else "pr_closed", **ev))
                elif state == "OPEN" and prev is not None and prev.get("head") != cur["head"]:
                    out.append(K.Event("head_pushed", **ev, data={"previous_sha": prev.get("head")}))
                seen[key] = cur
        _save(self.f, st)
        return out, errors


class ReleaseSource:
    """New PackageVerified / FeatureRolledBack events from the release event store since the last cursor."""

    def __init__(self, cursor_file, repos, read):
        self.f, self.repos, self.read = cursor_file, repos, read

    def poll(self):
        cur, out = _load(self.f), []
        for repo in self.repos:
            rows = self.read(repo)
            last = int(cur.get(repo, 0))
            for r in rows:
                if r["seq"] <= last:
                    continue
                e = r["event"]
                if e["type"] == "PackageVerified":
                    out.append(K.Event("package_verified", repo=repo, package=e["data"].get("package_id"), sha=e.get("commit")))
                elif e["type"] == "FeatureRolledBack":
                    out.append(K.Event("package_rolled_back", repo=repo, package=e["data"].get("package_id"),
                                       data={"feature": e.get("feature"), "version": e.get("version")}))
                last = max(last, r["seq"])
            cur[repo] = last
        _save(self.f, cur)
        return out


class SpoolSource:
    """JSON event files dropped by the runner post-job hook (ci_job_done, lockfile_changed). Consumed files are removed."""

    def __init__(self, d):
        self.d = pathlib.Path(d)

    def poll(self):
        out, bad = [], []
        if not self.d.is_dir():
            return out, bad
        for f in sorted(self.d.glob("*.json")):
            try:
                out.append(K.Event.from_dict(json.loads(f.read_text())))
            except (ValueError, TypeError) as e:
                bad.append(f"{f.name}: {type(e).__name__}")
                f.rename(f.with_suffix(".bad"))
                continue
            f.unlink()
        return out, bad


class ScannerSource:
    def __init__(self, state_file, watch):
        self.f, self.watch = state_file, watch

    def _mtime(self, p):
        p = pathlib.Path(p)
        try:
            return max([p.stat().st_mtime] + ([k.stat().st_mtime for k in p.iterdir()] if p.is_dir() else []))
        except OSError:
            return None

    def poll(self):
        st, out = _load(self.f), []
        for p in self.watch:
            m = self._mtime(p)
            if m is None:
                continue
            if p in st and st[p] != m:
                out.append(K.Event("scanner_db_updated", data={"path": p}))
            st[p] = m
        _save(self.f, st)
        return out


def default_sources(c, fetch=gh_fetch, release_read=None):
    lc, var = c["lifecycle"], pathlib.Path(c["steward"]["var_dir"])
    repos = [r["repo"] for r in c["repos"]] + list(lc["events"].get("pr_closed", {}).get("extra_repos", []))
    if release_read is None:
        from .. import events as E
        store = E.store(c)
        release_read = store.read
    return {"github": GitHubPoller(var / "github.json", repos, fetch),
            "release": ReleaseSource(var / "release-cursor.json", [r["slug"] for r in c["repos"] if r.get("enabled")], release_read),
            "spool": SpoolSource(var / "spool"),
            "scanner": ScannerSource(var / "scanner.json", lc["events"].get("scanner_db_updated", {}).get("watch", []))}


def poll_all(srcs):
    events, errors = [], []
    ev, err = srcs["github"].poll(); events += ev; errors += err
    try:
        events += srcs["release"].poll()
    except Exception as e:
        errors.append(f"release: {type(e).__name__}")
    ev, err = srcs["spool"].poll(); events += ev; errors += err
    events += srcs["scanner"].poll()
    return events, errors
