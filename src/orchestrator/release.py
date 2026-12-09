"""Release management I/O layer: build packages from the event projection, cumulative cross-package regression,
differential verification on golden datasets, next-package planning (replay/pause/rollback), and the DEN demo.
All settings come from the config loader (config.py)."""
from __future__ import annotations
import json, pathlib, subprocess, uuid
from . import config as C, diffverify as D, events as E, packages as P


class ReleaseError(RuntimeError):
    pass


def loads(s):
    return json.loads(s)


def _git(mirror, *a, timeout=60):
    p = subprocess.run(["git", "-C", str(mirror), *a], capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise ReleaseError(f"git {a[0]} failed: {p.stderr.strip()[-200:]}")
    return p.stdout


def _manifest_runner(c, rc, pkg, ids):
    """DEN 'manifest' runner: CI-recorded status in regression/*.manifest at the package source SHA, plus the test
    location must still exist in that tree. It does not re-execute the suite (a 'command' runner would)."""
    sha, m = pkg["source_sha"], rc["mirror"]
    files = _git(m, "ls-tree", "-r", "--name-only", sha).splitlines()
    texts = [_git(m, "show", f"{sha}:{f}") for f in files if f.startswith("regression/") and f.endswith(".manifest")]
    return P.results_from_manifests(texts, ids, set(files))


RUNNERS = {"manifest": _manifest_runner}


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
    name = runner or rc.get("test_runner", "manifest")
    results = RUNNERS[name](c, rc, pkg, ids) if ids else {}
    rg = {**P.regression(pkg, earlier, results), "runner": name, "package_id": pkg_id,
          "own_tests": {t: results.get(t, "MISSING") for t in pkg["test_manifest"]} if ids else {}}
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
                              "lost": len(rg["lost"]), "failing": len(rg["failing"]), "runner": rg["runner"]},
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


async def demo(client, repo, task_queue=None, force=False):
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
        r = await run({"repo": repo, "mvp": m, "source_sha": _mvp_sha(evs, m)}, m)
        first = first or r["package_id"]
    changed = [e["feature"] for e in evs if e["type"] == "FeatureChanged" and e.get("mvp") == mvps[-1]]
    rb = plan(c, s, repo, mvps[-1], rollback={changed[0]: None}, actor="demo") if changed else None
    if rb:
        await run({"repo": repo, "mvp": mvps[-1], "source_sha": _mvp_sha(evs, mvps[-1]), "plan_id": rb["plan_id"], "against": first}, mvps[-1])
    pk = P.load_packages(c["release"]["packages_dir"], repo)
    ids = list(runs)
    out = {"packages": [p for p in pk if p["package_id"] in ids], "runs": runs,
           "rollback": {k: v for k, v in (rb or {}).items() if k != "events_view"}, "chain": E.verify_chain(s.read(repo))}
    (_dir(c, "var_dir", repo) / "demo.json").write_text(json.dumps(out, indent=1))
    return out
