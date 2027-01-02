"""Functional: build -> cross-package regression -> differential verification -> plan (pause/replay/rollback) on a real tiny repo."""
import json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
from orchestrator import config as C, events as E, ingest as I, release as R


def ctx(fx):
    c = C.load(path=fx.cfg_path, env={}); s = E.store(c); I.backfill(s, fx.backfill); return c, s


def types(s):
    return [r["event"]["type"] for r in s.read("fx")]


def test_full_cycle_with_rollback_and_pause(fxrepo):
    c, s = ctx(fxrepo)
    p1 = R.build(c, s, "fx", "MVP-1", fxrepo.c1)
    assert p1["package_id"] == "fx-1.0.0" and R.regress(c, s, "fx", "fx-1.0.0")["ok"]
    v1 = R.verify(c, s, "fx", "fx-1.0.0")
    assert v1["verdict"] == "verified" and v1["against"] is None and v1["records"] == []          # baseline package
    R.build(c, s, "fx", "MVP-2", fxrepo.c2)
    rg = R.regress(c, s, "fx", "fx-2.0.0")
    assert rg["ok"] and rg["inherited"] == ["T1"] and rg["matrix"] == {"fx-1.0.0": {"F1": "green"}}
    v2 = R.verify(c, s, "fx", "fx-2.0.0")
    assert v2["verdict"] == "verified" and v2["against"] == "fx-1.0.0"
    rec = v2["records"][0]
    assert rec["feature"] == "DEN-S2" or rec["feature"] == "F1"
    assert rec["result"]["expected_matched"] == 1 and rec["byte_equal"] is False
    # rollback F1 to v1: pinned package must be byte-for-byte equal to the old package for F1
    plan = R.plan(c, s, "fx", "MVP-2", rollback={"F1": None}, actor=("a" + "li"))
    assert plan["rolled_back"][0]["to_version"] == 1
    assert (pathlib.Path(c["release"]["plans_dir"]) / "fx" / f"{plan['plan_id']}.patch").read_text().startswith("diff --git a/src/f.ts")
    p3 = R.build(c, s, "fx", "MVP-2", fxrepo.c2, plan_id=plan["plan_id"])
    assert p3["semver"] == "2.1.0" and {f["id"]: f["commit"] for f in p3["features"]}["F1"] == fxrepo.c1
    assert R.regress(c, s, "fx", "fx-2.1.0")["ok"]
    v3 = R.verify(c, s, "fx", "fx-2.1.0", against="fx-1.0.0")
    assert v3["verdict"] == "verified" and v3["records"][0]["byte_equal"] is True and v3["rollback"] is True
    # pause F2: excluded with its own tests, shared/inherited ones still run
    plan2 = R.plan(c, s, "fx", "MVP-2", pause=["F2"], replay=["F1"], actor=("a" + "li"))
    p4 = R.build(c, s, "fx", "MVP-2", fxrepo.c2, plan_id=plan2["plan_id"])
    assert "F2" not in [f["id"] for f in p4["features"]] and p4["excluded_tests"] == ["T2"]
    t = types(s)
    for want in ("PackageBuilt", "PackageVerified", "FeatureRolledBack", "FeaturePaused", "FeatureReplayed", "PackagePlanned"):
        assert want in t
    assert E.verify_chain(s.read("fx"))["ok"]
    assert R.load_plan(c, "fx", plan["plan_id"])["plan_id"] == plan["plan_id"]


def test_unexpected_diff_rejects_with_report(fxrepo):
    fxrepo.expected.write_text("diffs: []\n")
    c, s = ctx(fxrepo)
    R.build(c, s, "fx", "MVP-1", fxrepo.c1); R.build(c, s, "fx", "MVP-2", fxrepo.c2)
    R.regress(c, s, "fx", "fx-2.0.0")
    v = R.verify(c, s, "fx", "fx-2.0.0")
    assert v["verdict"] == "rejected" and v["records"][0]["result"]["unexpected"][0]["index"] == 0
    last = s.read("fx")[-1]["event"]
    assert last["type"] == "PackageRejected" and last["data"]["diff_report"]


def test_lost_inherited_test_rejects(fxrepo):
    c, s = ctx(fxrepo)
    R.build(c, s, "fx", "MVP-1", fxrepo.c1)
    p2 = R.build(c, s, "fx", "MVP-2", fxrepo.c2)
    R.RUNNERS["manifest_override"] = lambda cfg, rc, pkg, ids: {i: ("MISSING" if i == "T1" else "PASS") for i in ids}
    try:
        rg = R.regress(c, s, "fx", "fx-2.0.0", runner="manifest_override")
    finally:
        R.RUNNERS.pop("manifest_override")
    assert not rg["ok"] and rg["lost"] == ["T1"]
    assert R.verify(c, s, "fx", "fx-2.0.0")["verdict"] == "rejected"


def test_verify_requires_regression_first_and_unknown_package(fxrepo):
    c, s = ctx(fxrepo)
    R.build(c, s, "fx", "MVP-1", fxrepo.c1)
    import pytest
    with pytest.raises(R.ReleaseError, match="regression"):
        R.verify(c, s, "fx", "fx-1.0.0")
    with pytest.raises(R.ReleaseError, match="unknown package"):
        R.regress(c, s, "fx", "fx-9.0.0")
    with pytest.raises(R.ReleaseError, match="unknown plan"):
        R.build(c, s, "fx", "MVP-2", fxrepo.c2, plan_id="nope")
