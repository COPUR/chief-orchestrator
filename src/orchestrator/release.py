"""Release management I/O layer: build packages from the event projection, cumulative cross-package regression,
differential verification on golden datasets, next-package planning (replay/pause/rollback), and the DEN demo.
All settings come from the config loader (config.py)."""
from __future__ import annotations
import contextlib, json, os, pathlib, shutil, signal, subprocess, tempfile, time, uuid
import xml.etree.ElementTree as ET
from . import config as C, diffverify as D, events as E, gates, limiter as L, packages as P


class ReleaseError(RuntimeError):
    pass


def loads(s):
    return json.loads(s)


def _git(mirror, *a, timeout=60):
    p = subprocess.run(["git", "-C", str(mirror), *a], capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise ReleaseError(f"git {a[0]} failed: {p.stderr.strip()[-200:]}")
    return p.stdout


def _guard():
    from . import activities as A
    return A.mac_guard()


def _slots(c):
    lim = c["limiter"]
    return L.HeavySlots(lim["lock_dir"], lim["stale_seconds"])


def _manifest_texts(rc, sha):
    m = rc["mirror"]
    files = _git(m, "ls-tree", "-r", "--name-only", sha).splitlines()
    return [_git(m, "show", f"{sha}:{f}") for f in files if f.startswith("regression/") and f.endswith(".manifest")], set(files)


def _manifest_runner(c, rc, pkg, ids):
    """PRE-CHECK only: CI-recorded status in regression/*.manifest at the package source SHA, plus the test location must
    still exist in that tree. It does NOT re-execute the suite; results are labelled 'precheck'."""
    texts, files = _manifest_texts(rc, pkg["source_sha"])
    return P.results_from_manifests(texts, ids, files)


def parse_results(fmt, text, ids, locs):
    """Map a test run's result file to {test id: PASS|FAIL|SKIP|MISSING} for the requested ids."""
    st = {}
    try:
        if fmt == "lines":
            for ln in text.splitlines():
                parts = ln.split()
                if len(parts) >= 2 and not ln.lstrip().startswith("#"):
                    st[parts[0]] = parts[1].upper()
        elif fmt == "junit":
            for tc in ET.fromstring(text).iter("testcase"):
                bad = tc.find("failure") is not None or tc.find("error") is not None
                v = "FAIL" if bad else "SKIP" if tc.find("skipped") is not None else "PASS"
                st[tc.get("name")] = v
                if tc.get("classname"):
                    st[f"{tc.get('classname')}::{tc.get('name')}"] = v
        elif fmt == "cucumber-json":
            by_loc = {}
            for feat in json.loads(text):
                for el in feat.get("elements", []):
                    if el.get("type") == "background":
                        continue
                    res = [(x.get("result") or {}).get("status") for x in el.get("steps", [])]
                    by_loc[f"{feat.get('uri')}:{el.get('line')}"] = ("PASS" if res and all(r == "passed" for r in res) else
                                                                     "SKIP" if not res or any(r in ("skipped", "pending", "undefined") for r in res) and "failed" not in res else "FAIL")
            st = {i: by_loc[locs[i]] for i in ids if i in locs and locs[i] in by_loc}
        else:
            raise ReleaseError(f"results_format {fmt!r} is not supported")
    except (ET.ParseError, ValueError, TypeError, AttributeError) as e:
        raise ReleaseError(f"cannot parse {fmt} results: {str(e)[:120]}")
    return {i: st.get(i, "MISSING") for i in ids}


def _run_group(cmd, cwd, env, timeout, touch):
    p = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    end = time.monotonic() + timeout
    while True:
        try:
            out, _ = p.communicate(timeout=max(0.05, min(30, end - time.monotonic())))
            return p.returncode, out or ""
        except subprocess.TimeoutExpired:
            if time.monotonic() >= end:
                os.killpg(p.pid, signal.SIGKILL); p.communicate()
                raise ReleaseError(f"test command timed out after {timeout}s")
            touch()


def _command_runner(c, rc, pkg, ids):
    """Re-executes the suite in a throwaway worktree of the package source SHA, through the global slot limiter (waits while
    mac_guard defers), with a minimal environment (no tokens). Results come from the configured result file."""
    cmd = rc.get("test_command")
    if not cmd:
        raise ReleaseError(f"{rc['slug']}: no test_command configured for the command runner")
    sha, m, lim = pkg["source_sha"], rc["mirror"], c["limiter"]
    texts, _ = _manifest_texts(rc, sha) if rc["results_format"] == "cucumber-json" else ([], set())
    locs = {r["id"]: r["loc"] for t in texts for r in gates.parse_manifest(t)["rows"]}
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR") if k in os.environ}
    env.update({k: os.environ[k] for k in rc.get("test_env_passthrough", []) if k in os.environ}); env["CI"] = "1"
    slots = _slots(c)
    with L.slot(f"{rc['slug']}:regress", _guard, slots, lim, lim["wait_s"], lim["poll_s"]) as i:
        td = pathlib.Path(tempfile.mkdtemp(prefix="reg-")); wt = td / "wt"; results = td / "results.out"
        _git(m, "worktree", "add", "-q", "--detach", str(wt), sha)
        try:
            cwd = wt / rc.get("test_cwd", ".")
            touch = lambda: slots.touch(i)
            sub = lambda a: [x.replace("{results}", str(results)) for x in a]
            if rc.get("test_prepare"):
                rcode, out = _run_group(sub(rc["test_prepare"]), cwd, env, rc["test_timeout_s"], touch)
                if rcode != 0:
                    raise ReleaseError(f"test prepare step failed ({rcode}): {out[-160:]}")
            _run_group(sub(cmd), cwd, env, rc["test_timeout_s"], touch)       # exit code alone does not decide: results do
            if not results.exists():
                raise ReleaseError("test command wrote no results file ({results} not created)")
            return parse_results(rc["results_format"], results.read_text(), ids, locs)
        finally:
            subprocess.run(["git", "-C", m, "worktree", "remove", "--force", str(wt)], capture_output=True)
            shutil.rmtree(td, ignore_errors=True)


RUNNERS = {"manifest": _manifest_runner, "command": _command_runner}
HEAVY = {"command"}
EVIDENCE = {"command": "re-executed", "manifest": "precheck"}
LABELS = {"re-executed": "Re-executed: inherited suite re-run at the package source SHA",
          "precheck": "Pre-check: CI-recorded status, not re-run"}


def rollback_patch(mirror, from_commit, to_commit, paths):
    return _git(mirror, "diff", "--no-color", from_commit, to_commit, "--", *paths)


def _evs(s, repo):
    return [r["event"] for r in s.read(repo)]


def _dir(c, key, repo):
    d = pathlib.Path(c["release"][key]) / repo; d.mkdir(parents=True, exist_ok=True); return d


def _pkg(c, repo, pkg_id):
    p = pathlib.Path(c["release"]["packages_dir"]) / repo / f"{pkg_id}.json"
    if not p.exists():
        raise ReleaseError(f"unknown package {pkg_id}")
    return json.loads(p.read_text())


def load_plan(c, repo, plan_id):
    p = pathlib.Path(c["release"]["plans_dir"]) / repo / f"{plan_id}.json"
    if not p.exists():
        raise ReleaseError(f"unknown plan {plan_id}")
    return json.loads(p.read_text())


def build(c, s, repo, mvp, sha, plan_id=None):
    pl = load_plan(c, repo, plan_id) if plan_id else None
    evs = pl["events_view"] if pl else _evs(s, repo)
    fs = E.featureset(evs, mvp)
    if not fs:
        raise ReleaseError(f"{repo} {mvp}: empty featureset (no feature events; run backfill/ingest)")
    pkg = P.build_manifest(repo, fs, mvp, sha, P.load_packages(c["release"]["packages_dir"], repo), plan=pl)
    P.save_package(c["release"]["packages_dir"], pkg)
    s.append(E.make_event("PackageBuilt", repo, actor="orchestrator", mvp=mvp, commit=sha, tests=pkg["test_manifest"],
                          data={"package_id": pkg["package_id"], "semver": pkg["semver"], "plan_id": plan_id,
                                "features": {f["id"]: f["version"] for f in pkg["features"]},
                                "paused": pkg["paused"], "rolled_back": pkg["rolled_back"]}))
    return pkg


def regress(c, s, repo, pkg_id, runner=None):
    pkg = _pkg(c, repo, pkg_id); rc = C.repo(c, repo)
    earlier = P.earlier_sharing(pkg, P.load_packages(c["release"]["packages_dir"], repo))
    ids = sorted({t for o in earlier for f in o["features"] for t in f["tests"]} | set(pkg["test_manifest"]))
    name = runner or rc.get("test_runner") or "command"
    if name not in RUNNERS:
        raise ReleaseError(f"unknown runner {name}")
    results = RUNNERS[name](c, rc, pkg, ids) if ids else {}
    ev = EVIDENCE.get(name, "precheck")
    own = {t: results.get(t, "MISSING") for t in pkg["test_manifest"]} if ids else {}
    own_failing = sorted(t for t, v in own.items() if v not in ("PASS", "FROZEN")) if ev == "re-executed" else []
    rg = P.regression(pkg, earlier, results)
    rg.update(ok=rg["ok"] and not own_failing, runner=name, evidence=ev, label=LABELS[ev], package_id=pkg_id,
              own_tests=own, own_failing=own_failing)
    (_dir(c, "var_dir", repo) / f"{pkg_id}.regression.json").write_text(json.dumps(rg, indent=1))
    return rg


def _record_for(c, rc, fid, old, new, pkgs):
    fcfg = rc.get("features", {}).get(fid, {})
    if not (fcfg.get("probe") and fcfg.get("golden")):
        return None
    root = pathlib.Path(c["root"])
    ds = D.dataset(root / fcfg["golden"])
    o = D.run_probe(rc["mirror"], old["commit"], fcfg["probe"], ds["inputs"])
    n = D.run_probe(rc["mirror"], new["commit"], fcfg["probe"], ds["inputs"])
    diffs = D.compare([loads(x) for x in o], [loads(x) for x in n], ds["volatile"])
    changed = new["version"] != old["version"]
    exp = []
    if changed:
        hist = new.get("expected_diff")
        exp = D.load_expected(root / hist) if hist else []
    res = D.verdict(diffs, changed, exp)
    r = D.record(pkgs[0], pkgs[1], fid, ds, o, n, res, (old["version"], new["version"]))
    return r


def verify(c, s, repo, pkg_id, against=None):
    pkg = _pkg(c, repo, pkg_id); rc = C.repo(c, repo)
    rp = _dir(c, "var_dir", repo) / f"{pkg_id}.regression.json"
    if not rp.exists():
        raise ReleaseError(f"{pkg_id}: run the cross-package regression before verification")
    rg = json.loads(rp.read_text())
    pkgs = P.load_packages(c["release"]["packages_dir"], repo)
    if against is None:
        prior = P.earlier_sharing(pkg, pkgs)
        old = prior[-1] if prior else None
    else:
        old = _pkg(c, repo, against)
    records = []
    if old:
        hist = {}
        for e in _evs(s, repo):
            if e["type"] in ("FeatureAdded", "FeatureChanged"):
                hist[(e["feature"], e["version"])] = e["data"].get("expected_diff")
        of = {f["id"]: f for f in old["features"]}
        for f in pkg["features"]:
            if f["id"] in of:
                new = {**f, "expected_diff": hist.get((f["id"], f["version"]))}
                r = _record_for(c, rc, f["id"], of[f["id"]], new, (old["package_id"], pkg_id))
                if r:
                    records.append(r)
    bad_reg = not rg["ok"]
    unexpected = [d for r in records for d in r["result"]["unexpected"]]
    verdict = "rejected" if (bad_reg or unexpected) else "verified"
    rollback = bool(pkg["rolled_back"])
    summary = {"package_id": pkg_id, "against": old["package_id"] if old else None, "rollback": rollback,
               "regression": {"inherited_green": len(rg["inherited"]) - len(rg["lost"]) - len(rg["failing"]),
                              "lost": len(rg["lost"]), "failing": len(rg["failing"]), "runner": rg["runner"],
                              "evidence": rg["evidence"], "label": rg["label"]},
               "records": [{k: r[k] for k in ("feature", "byte_equal", "dataset_version", "inputs_sha256",
                                               "outputs_old_sha256", "outputs_new_sha256", "feature_versions")} |
                           {"verdict": r["result"]["verdict"], "expected_matched": r["result"]["expected_matched"]} for r in records],
               "cve_high_critical": None}
    rep = _dir(c, "var_dir", repo) / f"{pkg_id}.verification.json"
    rep.write_text(json.dumps({"records": records, "regression": rg, "verdict": verdict}, indent=1))
    if verdict == "verified":
        s.append(E.make_event("PackageVerified", repo, actor="orchestrator", mvp=pkg["mvp"], commit=pkg["source_sha"], data=summary))
    else:
        summary["diff_report"] = {"unexpected": unexpected, "lost": rg["lost"], "failing": rg["failing"], "file": str(rep)}
        s.append(E.make_event("PackageRejected", repo, actor="orchestrator", mvp=pkg["mvp"], commit=pkg["source_sha"], data=summary))
    return {"verdict": verdict, "against": summary["against"], "records": records, "rollback": rollback, "report": str(rep)}


def plan(c, s, repo, mvp, replay=(), pause=(), rollback=None, actor="cli"):
    evs = _evs(s, repo)
    out = P.plan(evs, repo, mvp, replay=replay, pause=pause, rollback=rollback, actor=actor)
    p = out["plan"]; d = _dir(c, "plans_dir", repo)
    if p["rolled_back"]:
        proj = E.project(evs); rc = C.repo(c, repo)
        patch = "".join(rollback_patch(rc["mirror"], proj[r["id"]]["commit"], r["commit"], proj[r["id"]]["paths"]) for r in p["rolled_back"])
        (d / f"{p['plan_id']}.patch").write_text(patch)
        p["patch"] = str(d / f"{p['plan_id']}.patch")
    for e in out["events"]:
        s.append(e)
    (d / f"{p['plan_id']}.json").write_text(json.dumps(p, indent=1))
    return p


def _mvp_sha(evs, mvp):
    shas = [e["commit"] for e in evs if e["type"] in ("FeatureAdded", "FeatureChanged") and e.get("mvp") == mvp and e.get("commit")]
    if not shas:
        raise ReleaseError(f"no commit recorded for {mvp}")
    return shas[-1]


async def demo(client, repo, task_queue=None, force=False, runner="manifest"):
    """Two packages from real history, cross-package regression + differential verification, then a rollback of the
    changed feature that must be byte-for-byte equal to the first package. All builds run as Temporal BuildPackage."""
    from . import ingest as I, release_wf as RW
    c = C.cfg(); s = E.store(c)
    if c["release"]["store"] == "pg":
        s.ensure_schema()
    bf = c["release"].get("backfill", {}).get(repo)
    if bf:
        I.backfill(s, pathlib.Path(c["root"]) / bf)
    rc = C.repo(c, repo); q = task_queue or rc["queue"]
    evs = _evs(s, repo)
    if not force and any(e["type"] == "PackageBuilt" for e in evs):
        raise ReleaseError(f"{repo}: packages already exist in this append-only log; the demo runs once (force=True to add more)")
    evs = evs; mvps = sorted({e["mvp"] for e in evs if e.get("mvp")}, key=E.mvp_num)[:2]
    runs, tag = {}, uuid.uuid4().hex[:6]

    async def run(inp, mvp):
        r = await client.execute_workflow(RW.BuildPackage.run, inp, id=RW.package_wf_id(repo, mvp, tag + uuid.uuid4().hex[:4]), task_queue=q)
        runs[r["package_id"]] = r
        return r
    first = None
    for m in mvps:
        r = await run({"repo": repo, "mvp": m, "source_sha": _mvp_sha(evs, m), "runner": runner}, m)
        first = first or r["package_id"]
    changed = [e["feature"] for e in evs if e["type"] == "FeatureChanged" and e.get("mvp") == mvps[-1]]
    rb = plan(c, s, repo, mvps[-1], rollback={changed[0]: None}, actor="demo") if changed else None
    if rb:
        await run({"repo": repo, "mvp": mvps[-1], "source_sha": _mvp_sha(evs, mvps[-1]), "plan_id": rb["plan_id"], "against": first, "runner": runner}, mvps[-1])
    pk = P.load_packages(c["release"]["packages_dir"], repo)
    ids = list(runs)
    out = {"packages": [p for p in pk if p["package_id"] in ids], "runs": runs,
           "rollback": {k: v for k, v in (rb or {}).items() if k != "events_view"}, "chain": E.verify_chain(s.read(repo))}
    (_dir(c, "var_dir", repo) / "demo.json").write_text(json.dumps(out, indent=1))
    return out
