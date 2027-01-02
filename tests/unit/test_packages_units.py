"""Unit: package manifests, shared-feature selection, cumulative cross-package regression and next-package planning."""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import events as E, packages as P


def ev(t, f, v, mvp, commit, tests, paths=None, **kw):
    return E.make_event(t, "den", feature=f, version=v, actor="chief-den", commit=commit, pr=1, mvp=mvp,
                        tests=tests, paths=paths or [f.lower() + ".ts"], ts="2026-12-06T05:05:35Z", **kw)


EVS = [ev("FeatureAdded", "A", 1, "MVP-1", "c1", ["A1", "SH"]), ev("FeatureAdded", "B", 1, "MVP-1", "c1", ["B1", "SH"]),
       ev("FeatureChanged", "A", 2, "MVP-2", "c2", ["A1", "A2", "SH"]), ev("FeatureAdded", "C", 1, "MVP-2", "c2", ["C1"])]


def pkg(mvp, existing=(), plan=None, sha="s"):
    return P.build_manifest("den", E.featureset(EVS if plan is None else plan["events_view"], mvp), mvp, sha, list(existing),
                            plan=plan, ts="2026-12-09T05:00:00Z")


def test_manifest_fields_and_semver():
    p1 = pkg("MVP-1", sha="c1")
    assert p1["package_id"] == "den-1.0.0" and p1["semver"] == "1.0.0" and p1["source_sha"] == "c1"
    assert [f["id"] for f in p1["features"]] == ["A", "B"] and p1["test_manifest"] == ["A1", "B1", "SH"]
    assert p1["image_digests"] == "veri yok" and p1["sbom_ref"] == "veri yok"
    p2 = pkg("MVP-2", [p1], sha="c2"); p2b = pkg("MVP-2", [p1, p2], sha="c2")
    assert (p2["semver"], p2b["semver"]) == ("2.0.0", "2.1.0")
    assert {f["id"]: f["version"] for f in p2["features"]} == {"A": 2, "B": 1, "C": 1}
    assert P.build_manifest("den", {}, "MVP-3", "s", [], image_digests=["sha256:ab"], sbom_ref="sbom:1")["image_digests"] == ["sha256:ab"]


def test_shared_features_and_earlier_packages():
    p1 = pkg("MVP-1"); p2 = pkg("MVP-2", [p1])
    other = P.build_manifest("den", {"Z": {"version": 1, "commit": "x", "paths": [], "tests": ["Z1"], "pinned": False}}, "MVP-1", "s", [p1])
    assert P.shared_features(p2, p1) == ["A", "B"]
    assert [p["package_id"] for p in P.earlier_sharing(p2, [p1, other, p2])] == ["den-1.0.0"]


def test_regression_ok_lost_failing_and_matrix():
    p1 = pkg("MVP-1"); p2 = pkg("MVP-2", [p1])
    ok = P.regression(p2, [p1], {"A1": "PASS", "B1": "PASS", "SH": "PASS", "A2": "PASS", "C1": "PASS"})
    assert ok["ok"] and ok["inherited"] == ["A1", "B1", "SH"] and ok["matrix"]["den-1.0.0"] == {"A": "green", "B": "green"}
    bad = P.regression(p2, [p1], {"A1": "PASS", "SH": "FAIL"})
    assert not bad["ok"] and bad["lost"] == ["B1"] and bad["failing"] == ["SH"]
    assert bad["matrix"]["den-1.0.0"] == {"A": "red", "B": "lost"}
    assert P.regression(p1, [], {})["ok"] is True and P.regression(p1, [], {})["inherited"] == []


def test_plan_pause_excludes_only_own_tests_and_replay_reincludes():
    out = P.plan(EVS, "den", "MVP-2", pause=["B"], replay=["A"], actor="a" "li")
    types = [e["type"] for e in out["events"]]
    assert types == ["FeatureReplayed", "FeaturePaused", "PackagePlanned"]
    plan = out["plan"]
    assert plan["paused"] == ["B"] and plan["replayed"] == ["A"]
    p1 = pkg("MVP-1"); p = pkg("MVP-2", [p1], plan=plan)
    assert "B" not in [f["id"] for f in p["features"]] and "B1" in p["excluded_tests"] and "SH" in p["test_manifest"]
    r = P.regression(p, [p1], {t: "PASS" for t in p["test_manifest"]})
    assert r["ok"] and "B1" not in r["inherited"] and "SH" in r["inherited"]     # shared test still runs


@pytest.mark.parametrize("kw,msg", [({"pause": ["X"]}, "unknown feature"), ({"pause": ["A"], "replay": ["A"]}, "both"),
                                    ({"rollback": {"B": None}}, "no previous"), ({"rollback": {"A": 5}}, "version 5")])
def test_plan_rejects_bad_requests(kw, msg):
    with pytest.raises(P.PlanError, match=msg):
        P.plan(EVS, "den", "MVP-2", actor="a" "li", **kw)


def test_rollback_pins_previous_version_and_regression_ignores_newer_only_tests():
    out = P.plan(EVS, "den", "MVP-2", rollback={"A": None}, actor="a" "li")
    rb = out["events"][0]
    assert rb["type"] == "FeatureRolledBack" and rb["version"] == 1 and rb["commit"] == "c1"
    assert rb["data"]["from_version"] == 2 and rb["data"]["strategy"] == "path-pin" and rb["tests"] == ["A1", "SH"]
    plan = out["plan"]; assert plan["rolled_back"] == [{"id": "A", "from_version": 2, "to_version": 1, "commit": "c1"}]
    p1 = pkg("MVP-1"); p2 = pkg("MVP-2", [p1]); p3 = pkg("MVP-2", [p1, p2], plan=plan)
    fa = next(f for f in p3["features"] if f["id"] == "A")
    assert fa["version"] == 1 and fa["commit"] == "c1" and fa["pinned"] is True
    r = P.regression(p3, [p1, p2], {t: "PASS" for t in ["A1", "B1", "SH", "C1"]})
    assert r["ok"], r                                   # A2 (only in v2) is not "lost" after rolling A back


def test_rollback_refuses_shared_paths_and_missing_down_migration():
    evs = EVS + [ev("FeatureChanged", "B", 2, "MVP-2", "c3", ["B1"], paths=["a.ts"])]
    with pytest.raises(P.PlanError, match="flag variant"):
        P.plan(evs, "den", "MVP-2", rollback={"B": None}, actor="a" "li")
    evs2 = EVS + [ev("FeatureChanged", "C", 2, "MVP-2", "c4", ["C1"], data={"migrations": {"up": "m1.js", "down": None}})]
    with pytest.raises(P.PlanError, match="down-migration"):
        P.plan(evs2, "den", "MVP-2", rollback={"C": None}, actor="a" "li")


def test_results_from_manifests():
    txt = "# Coverage: 90.0% Lines\nA1 | f.feature:1 | @mvp | a | PASS\nB1 | g.feature:2 | @mvp | b | FAIL\nZ | h.feature:1 | @x | z | FROZEN\n"
    r = P.results_from_manifests([txt], ["A1", "B1", "C1", "Z"], existing_paths={"f.feature", "h.feature"})
    assert r == {"A1": "PASS", "B1": "MISSING", "C1": "MISSING", "Z": "FROZEN"}


def test_save_and_load_packages(tmp_path):
    p1 = pkg("MVP-1"); P.save_package(tmp_path, p1)
    assert P.load_packages(tmp_path, "den")[0]["package_id"] == "den-1.0.0" and P.load_packages(tmp_path, "x") == []
