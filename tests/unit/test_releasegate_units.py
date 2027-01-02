"""Unit (9 Dec 2026, the owner's decision 2): feature declarations are mandatory for chief PRs. A PR with a feature:<ID>:<change>
label but no .release/feature.yaml fails the gate with a clear message. Real git fixtures."""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import pytest
from orchestrator import events as E, export as X, releasegate as RG
from gitfx import POLICY, make_repo, branch

POL = {**POLICY, "release": {"require_declaration": True, "require_export": True,
                              "declaration": ".release/feature.yaml", "export": ".release/events.jsonl"}}
DECL = "features:\n  - {id: F1, change: added, tests: [T1], paths: [src/a.ts]}\n"


@pytest.fixture()
def r(tmp_path):
    return make_repo(tmp_path)


def good_export(tmp_path):
    s = E.FileStore(tmp_path / "ev")
    s.append(E.make_event("FeatureAdded", "fx", feature="F1", version=1, actor="a", commit="c", mvp="MVP-1", ts="2026-12-06T05:05:35Z"))
    return X.render(s.read("fx"))


def run(r, head, labels=(), pol=POL):
    return RG.check(str(r), "main", head, pol, list(labels))


def codes(res):
    return [v["code"] for v in res["violations"]]


def test_label_without_declaration_fails_with_a_clear_message(r):
    h = branch(r, "b1", {"src/a.ts": "export const a = 2;\n"})
    res = run(r, h, ["feature:F1:changed"])
    assert res["ok"] is False and "feature_declaration_missing" in codes(res)
    msg = next(v["detail"] for v in res["violations"] if v["code"] == "feature_declaration_missing")
    assert "feature:F1:changed" in msg and ".release/feature.yaml" in msg and "add" in msg.lower()


def test_implementation_change_without_declaration_fails_even_without_label(r):
    h = branch(r, "b2", {"src/a.ts": "export const a = 3;\n"})
    res = run(r, h)
    assert "feature_declaration_missing" in codes(res) and "implementation" in res["violations"][0]["detail"]


def test_declaration_and_export_present_passes(r, tmp_path):
    h = branch(r, "b3", {"src/a.ts": "export const a = 4;\n", ".release/feature.yaml": DECL, ".release/events.jsonl": good_export(tmp_path)})
    res = run(r, h, ["feature:F1:added"])
    assert res == {"ok": True, "violations": [], "metrics": {"applies": True, "declared": ["F1"], "labels": ["F1:added"], "export_events": 1}}


def test_non_chief_pr_is_exempt(r):
    h = branch(r, "b4", {"package.json": "{}\n"})                 # dependency bump: no impl files, no label
    assert run(r, h) == {"ok": True, "violations": [], "metrics": {"applies": False}}


def test_stale_declaration_from_an_earlier_pr_does_not_count(r):
    sh_h = branch(r, "b5", {".release/feature.yaml": DECL})
    from gitfx import sh
    sh(r, "checkout", "-q", "main"); sh(r, "merge", "-q", "--no-ff", "b5", "-m", "m")
    h = branch(r, "b6", {"src/a.ts": "export const a = 5;\n"})
    assert "feature_declaration_missing" in codes(run(r, h))


def test_invalid_and_mismatching_declarations(r, tmp_path):
    exp = good_export(tmp_path)
    h = branch(r, "b7", {"src/a.ts": "x\n", ".release/feature.yaml": "features:\n  - {id: F1, change: exploded}\n", ".release/events.jsonl": exp})
    assert "feature_declaration_invalid" in codes(run(r, h))
    h2 = branch(r, "b8", {"src/a.ts": "y\n", ".release/feature.yaml": DECL, ".release/events.jsonl": exp})
    res = run(r, h2, ["feature:F2:added", "feature:F1:changed"])
    assert codes(res).count("feature_declaration_mismatch") == 2
    assert "F2" in res["violations"][0]["detail"]
    h3 = branch(r, "b9", {"src/a.ts": "z\n", ".release/feature.yaml": ":\n- [", ".release/events.jsonl": exp})
    assert "feature_declaration_invalid" in codes(run(r, h3))


def test_export_missing_broken_or_secret_blocks(r, tmp_path):
    h = branch(r, "c1", {"src/a.ts": "q\n", ".release/feature.yaml": DECL})
    assert "release_export_missing" in codes(run(r, h))
    h2 = branch(r, "c2", {"src/a.ts": "w\n", ".release/feature.yaml": DECL, ".release/events.jsonl": "garbage\n"})
    assert "release_export_broken" in codes(run(r, h2))
    s = E.FileStore(tmp_path / "sec")
    s.append(E.make_event("AuditAction", "fx", actor="a", data={"n": "github_pat_" + "b" * 30}, ts="2026-12-06T05:05:35Z"))
    h3 = branch(r, "c3", {"src/a.ts": "e\n", ".release/feature.yaml": DECL, ".release/events.jsonl": X.render(s.read("fx"))})
    assert "release_export_secret" in codes(run(r, h3))


def test_policy_without_release_section_is_a_no_op_and_git_errors_fail_closed(r):
    h = branch(r, "d1", {"src/a.ts": "t\n"})
    assert run(r, h, pol=POLICY)["ok"] is True
    res = RG.check("/nonexistent-dir-xyz", "main", h, POL, [])
    assert res["ok"] is False and codes(res) == ["release_check_error"]


def test_export_not_required_when_policy_says_so(r):
    pol = {**POLICY, "release": {**POL["release"], "require_export": False}}
    h = branch(r, "d2", {"src/a.ts": "u\n", ".release/feature.yaml": DECL})
    assert run(r, h, pol=pol)["ok"] is True


def test_den_policy_enforces_release_section():
    import yaml
    p = yaml.safe_load((pathlib.Path(__file__).resolve().parents[2] / "policy/den.yaml").read_text())
    assert p["release"]["require_declaration"] is True and p["release"]["require_export"] is True


def test_malformed_feature_label_is_a_clear_violation(r):
    h = branch(r, "bad-label", {"README.md": "x\n"})
    res = run(r, h, ["feature:onlyone"])
    assert res["ok"] is False and "feature_declaration_invalid" in codes(res)


def test_declaration_with_no_features_is_invalid(r):
    h = branch(r, "empty-decl", {"src/a.ts": "export const a = 3;\n", ".release/feature.yaml": "features: []\n"})
    res = run(r, h, ["feature:F1:changed"])
    assert res["ok"] is False and "feature_declaration_invalid" in codes(res)
