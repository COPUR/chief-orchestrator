"""Deployable package manifests per MVP featureset, shared-feature selection, cumulative cross-package regression and
next-package planning (replay / pause / rollback). Pure functions; I/O lives in release.py."""
from __future__ import annotations
import json, pathlib, uuid
from . import events as E, gates

ROLLBACK_LIMITS = ("path-pin: the feature's owned paths are taken from the target version's commit (a reverse patch "
                   "limited to those paths). Shared files need a flag variant; data/schema changes need a declared "
                   "down-migration; external side effects are not reversible.")


class PlanError(ValueError):
    pass


def _semver_key(p):
    return tuple(int(x) for x in p["semver"].split("."))


def build_manifest(repo, fs, mvp, source_sha, existing, plan=None, image_digests=None, sbom_ref=None, ts=None) -> dict:
    paused = list((plan or {}).get("paused", []))
    inc = {k: v for k, v in fs.items() if k not in paused}
    major = E.mvp_num(mvp)
    minor = sum(1 for p in existing if p["repo"] == repo and int(p["semver"].split(".")[0]) == major)
    feats = [{"id": k, "version": v["version"], "commit": v["commit"], "paths": v["paths"], "tests": v["tests"],
              "pinned": bool(v.get("pinned"))} for k, v in sorted(inc.items())]
    tests = sorted({t for f in feats for t in f["tests"]})
    excluded = sorted({t for k in paused if k in fs for t in fs[k]["tests"]} - set(tests))
    semver = f"{major}.{minor}.0"
    return {"package_id": f"{repo}-{semver}", "semver": semver, "repo": repo, "mvp": mvp, "source_sha": source_sha,
            "features": feats, "paused": paused, "replayed": list((plan or {}).get("replayed", [])),
            "rolled_back": list((plan or {}).get("rolled_back", [])), "plan_id": (plan or {}).get("plan_id"),
            "test_manifest": tests, "excluded_tests": excluded,
            "image_digests": image_digests or "veri yok", "sbom_ref": sbom_ref or "veri yok", "created": ts or E.now()}


def _fmap(p):
    return {f["id"]: f for f in p["features"]}


def shared_features(new, old):
    return sorted(set(_fmap(new)) & set(_fmap(old)))


def earlier_sharing(new, pkgs):
    k = _semver_key(new)
    return sorted([p for p in pkgs if p["repo"] == new["repo"] and _semver_key(p) < k and shared_features(new, p)],
                  key=_semver_key)


def regression(new, earlier, results) -> dict:
    nf = _fmap(new)
    inherited, lost, failing, matrix = set(), set(), set(), {}
    for old in earlier:
        of = _fmap(old); row = {}
        for fid in shared_features(new, old):
            if nf[fid]["pinned"] and of[fid]["version"] > nf[fid]["version"]:
                row[fid] = "n/a (rolled back)"
                continue
            ids = of[fid]["tests"]; inherited |= set(ids)
            st = [results.get(t, "MISSING") for t in ids]
            l = [t for t, s in zip(ids, st) if s == "MISSING"]; bad = [t for t, s in zip(ids, st) if s not in ("PASS", "FROZEN", "MISSING")]
            lost |= set(l); failing |= set(bad)
            row[fid] = "lost" if l else "red" if bad else "green"
        matrix[old["package_id"]] = row
    return {"ok": not lost and not failing, "inherited": sorted(inherited), "lost": sorted(lost), "failing": sorted(failing),
            "matrix": matrix, "against": [p["package_id"] for p in earlier]}


def plan(evs, repo, mvp, replay=(), pause=(), rollback=None, actor="", ts=None) -> dict:
    rollback = dict(rollback or {})
    proj = {k: v for k, v in E.project(evs).items() if v["status"] == "live"}
    for f in list(replay) + list(pause) + list(rollback):
        if f not in proj:
            raise PlanError(f"unknown feature {f}")
    if set(replay) & set(pause):
        raise PlanError(f"feature(s) {sorted(set(replay) & set(pause))} cannot be both replayed and paused")
    pid = f"{repo}-{mvp}-{uuid.uuid4().hex[:8]}"
    out, rolled = [], []
    for f, to in rollback.items():
        cur = proj[f]
        others = [h for h in cur["history"] if h["version"] != cur["version"]]
        if to is not None:
            if to not in [h["version"] for h in others]:
                raise PlanError(f"{f} cannot be pinned to version {to} (current {cur['version']}, others {[h['version'] for h in others]})")
            tgt = next(h for h in others if h["version"] == to)
        else:
            older = [h for h in others if h["version"] < cur["version"]]
            if not older:
                raise PlanError(f"{f} has no previous version to roll back to")
            tgt = max(older, key=lambda h: h["version"])
        mig = (cur.get("data") or {}).get("migrations") or {}
        if mig.get("up") and not mig.get("down"):
            raise PlanError(f"{f} v{cur['version']} has an up-migration without a down-migration; rollback refused")
        mine = set(cur["paths"]) | set(tgt["paths"])
        for o, ov in proj.items():
            if o != f and mine & set(ov["paths"]):
                raise PlanError(f"{f} shares paths with {o}; path-pin is unsafe, it needs a flag variant")
        rolled.append({"id": f, "from_version": cur["version"], "to_version": tgt["version"], "commit": tgt["commit"]})
        out.append(E.make_event("FeatureRolledBack", repo, feature=f, version=tgt["version"], actor=actor, commit=tgt["commit"],
                                mvp=mvp, tests=tgt["tests"], paths=tgt["paths"], ts=ts,
                                data={"from_version": cur["version"], "strategy": "path-pin", "limits": ROLLBACK_LIMITS, "plan_id": pid}))
    for f in replay:
        out.append(E.make_event("FeatureReplayed", repo, feature=f, version=proj[f]["version"], actor=actor, mvp=mvp,
                                tests=proj[f]["tests"], paths=proj[f]["paths"], ts=ts, data={"plan_id": pid}))
    for f in pause:
        out.append(E.make_event("FeaturePaused", repo, feature=f, version=proj[f]["version"], actor=actor, mvp=mvp,
                                tests=proj[f]["tests"], paths=proj[f]["paths"], ts=ts, data={"plan_id": pid}))
    p = {"plan_id": pid, "repo": repo, "mvp": mvp, "paused": list(pause), "replayed": list(replay), "rolled_back": rolled,
         "actor": actor, "created": ts or E.now()}
    out.append(E.make_event("PackagePlanned", repo, actor=actor, mvp=mvp, ts=ts,
                            data={k: p[k] for k in ("plan_id", "mvp", "paused", "replayed", "rolled_back")}))
    p["events_view"] = list(evs) + out
    return {"plan": p, "events": out}


def results_from_manifests(texts, ids, existing_paths) -> dict:
    rows = {}
    for t in texts:
        for r in gates.parse_manifest(t)["rows"]:
            rows[r["id"]] = r
    out = {}
    for i in ids:
        r = rows.get(i)
        if r is None or r["loc"].split(":")[0] not in existing_paths:
            out[i] = "MISSING"
        else:
            s = r["status"].upper()
            out[i] = "FROZEN" if s.startswith("FROZEN") else s
    return out


def save_package(d, p):
    q = pathlib.Path(d) / p["repo"]; q.mkdir(parents=True, exist_ok=True)
    (q / f"{p['package_id']}.json").write_text(json.dumps(p, indent=1, sort_keys=True))


def load_packages(d, repo):
    q = pathlib.Path(d) / repo
    return sorted((json.loads(f.read_text()) for f in q.glob(f"{repo}-*.json")), key=_semver_key) if q.exists() else []
