"""More TDD-gate unit tests on real git fixtures: every violation code has a test that plants it."""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import pytest
from orchestrator import gates
from gitfx import POLICY, KPIS, MANIFEST, make_repo, branch


@pytest.fixture()
def r(tmp_path):
    return make_repo(tmp_path)


def codes(res):
    return {v["code"] for v in res["violations"]}


def gate(r, head, kpis=KPIS, **kw):
    return gates.tdd_gate(str(r), "main", head, POLICY, kpis, **kw)


def test_git_failure_raises_masked():
    with pytest.raises(RuntimeError):
        gates.git("/nonexistent-dir-xyz", "status")


def test_glob_question_mark_and_nonmatch():
    assert gates.glob_match("a/b1.ts", "a/b?.ts") and not gates.glob_match("a/b12.ts", "a/b?.ts")


def test_whole_suite_removed_is_missing_and_shrink(r):
    h = branch(r, "x", {"tests/integration/i.test.ts": None})
    c = codes(gate(r, h))
    assert {"suite_missing", "suite_shrink", "count_drop", "test_removed"} <= c


def test_new_skip_blocked(r):
    h = branch(r, "x", {"tests/unit/a.test.ts": "it.skip('adds', () => {});\nit('adds zero', () => {});\n"})
    assert "new_skip" in codes(gate(r, h))


def test_manifest_removed_and_weakened(r):
    h = branch(r, "x", {"regression/MVP-1.manifest": None})
    assert "manifest_removed" in codes(gate(r, h))
    h2 = branch(r, "y", {"regression/MVP-1.manifest": MANIFEST.replace("adds | PASS", "adds | FROZEN_SKIP", 1)})
    assert "inherited_weakened" in codes(gate(r, h2))


def test_coverage_below_baseline_and_threshold(r):
    h = branch(r, "x", {"regression/MVP-1.manifest": MANIFEST.replace("90.00", "80.00")})
    res = gate(r, h)
    assert "coverage_below" in codes(res) and res["metrics"]["coverage_baseline"] == 90.0
    h2 = branch(r, "z", {"regression/MVP-1.manifest": MANIFEST.replace("90.00", "88.00")})
    assert any("baseline" in v["detail"] for v in gate(r, h2)["violations"] if v["code"] == "coverage_below")


def test_coverage_unmeasured_when_no_number_anywhere(r):
    nocov = MANIFEST.replace("# Coverage: 90.00% Lines (90/100)\n", "")
    h = branch(r, "x", {"regression/MVP-1.manifest": nocov})
    assert "coverage_unmeasured" in codes(gate(r, h))


def test_coverage_summary_overrides_manifest(r):
    h = branch(r, "x", {"tests/unit/b.test.ts": "it('b', () => {});\n"}, {"src/b.ts": "export const b = 1;\n"})
    assert gate(r, h, coverage_summary={"lines": 95.5})["metrics"]["coverage_lines"] == 95.5


def test_implementation_before_tests_violates_test_first_unless_ci_evidence(r):
    h = branch(r, "x", {"src/b.ts": "export const b = 1;\n"}, {"tests/unit/b.test.ts": "it('b', () => {});\n"})
    assert "test_first" in codes(gate(r, h))
    ok = gate(r, h, ci_checks=[{"name": "ci/test-first-evidence", "workflow": "Test-First Evidence", "conclusion": "SUCCESS"}])
    assert "test_first" not in codes(ok)


def test_unmeasured_and_unmet_kpis(r):
    h = branch(r, "x", {"tests/unit/b.test.ts": "it('b', () => {});\n"})
    unm = gate(r, h, kpis=[{"name": "n", "measure": "mutation_score", "op": ">=", "target": 50}])
    assert "kpi_unmeasured" in codes(unm)
    unmet = gate(r, h, kpis=[{"name": "c", "measure": "coverage_lines", "op": ">=", "target": 99.0}])
    assert "kpi_unmet" in codes(unmet)


def test_policy_check_paths_deleted_tests_and_secret_files(r):
    h = branch(r, "x", {".github/workflows/ci.yml": "on: push\n", "tests/unit/a.test.ts": None, ".env": "A=1\n"})
    res = gates.policy_check(str(r), "main", h, POLICY, events=[])
    assert {"path_denied", "test_deleted", "secret_file"} <= codes(res)
    assert gates.policy_check(str(r), "main", "main", POLICY, events=[])["ok"]


def test_secret_scan_reports_scanner_error(r, monkeypatch):
    class P:
        returncode, stderr, stdout = 2, "boom github_pat_" + "a" * 30, ""
    monkeypatch.setattr(gates.subprocess, "run", lambda *a, **k: P())
    res = gates.secret_scan(str(r), "main", "main")
    assert not res["ok"] and res["violations"][0]["code"] == "scanner_error" and "aaaa" not in res["violations"][0]["detail"]


def test_kpi_unmeasured_status():
    st, rows = gates.eval_kpis([{"name": "x", "measure": "nope", "op": ">=", "target": 1}], {})
    assert st == "unmeasured" and rows[0]["value"] is None
    st2, _ = gates.eval_kpis([{"name": "a", "measure": "m", "op": "<=", "target": 1}, {"name": "b", "measure": "z", "op": ">=", "target": 1}], {"m": 5})
    assert st2 == "unmet"


def test_mask_non_string_and_private_key():
    from orchestrator.mask import mask
    assert mask(12345) == "12345"
    assert "PRIVATE" not in mask("-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----")


def test_inherited_rows_missing_when_file_deleted_or_test_renamed(r):
    h = branch(r, "x", {"features/a.feature": None})
    res = gate(r, h)
    assert "inherited_missing" in codes(res) and res["metrics"]["inherited_missing"] >= 1
    h2 = branch(r, "y", {"tests/unit/a.test.ts": "it('totally different', () => {});\nit('also different', () => {});\n"})
    assert "inherited_missing" in codes(gate(r, h2))
