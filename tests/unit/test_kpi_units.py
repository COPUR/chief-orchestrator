import json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import kpi

JUNIT = """<?xml version="1.0"?><testsuites><testsuite tests="4">
<testcase classname="tests.unit.test_a" name="test_one"/>
<testcase classname="tests.functional.test_b" name="test_two"/>
<testcase classname="tests.integration.test_c" name="test_three"><skipped message="x"/></testcase>
<testcase classname="tests.acceptance.test_d" name="test_four"><failure message="boom"/></testcase>
</testsuite></testsuites>"""


def test_parse_junit_outcomes_and_suites():
    r = kpi.parse_junit(JUNIT)
    assert r["tests.unit.test_a::test_one"] == "passed" and r["tests.integration.test_c::test_three"] == "skipped"
    assert r["tests.acceptance.test_d::test_four"] == "failed"
    assert kpi.suite_of("tests.functional.test_b::test_two") == "functional"


def test_evaluate_passes_when_everything_holds():
    res = {"tests.unit.test_a::t": "passed", "tests.unit.test_a::u": "passed", "tests.functional.test_b::f": "passed",
           "tests.integration.test_c::i": "passed", "tests.acceptance.test_d::a": "passed"}
    manifest = ["tests.unit.test_a::t", "tests.functional.test_b::f"]
    k = kpi.evaluate(res, manifest, coverage=91.2, shas_ok=True)
    assert k["status"] == "met" and k["inherited_missing"] == 0 and k["suites"]["unit"] == 2 and k["skipped"] == 0


@pytest.mark.parametrize("kw,fail", [
    (dict(coverage=80.0), "coverage"), (dict(shas_ok=False), "locked_tests_modified"),
])
def test_evaluate_fails_on_coverage_or_locked_files(kw, fail):
    res = {"a.b::t": "passed"}
    args = dict(coverage=95.0, shas_ok=True); args.update(kw)
    k = kpi.evaluate(res, ["a.b::t"], **args)
    assert k["status"] == "unmet" and fail in k["failed_kpis"]


def test_evaluate_fails_on_missing_skipped_failed_and_missing_suite():
    res = {"tests.unit.x::a": "skipped", "tests.unit.x::b": "failed"}
    k = kpi.evaluate(res, ["tests.unit.x::a", "tests.unit.x::gone"], coverage=99.0, shas_ok=True)
    assert set(k["failed_kpis"]) >= {"inherited_missing", "skipped", "failed", "suite_functional", "suite_integration", "suite_acceptance"}


def test_cli_main_reads_files_and_writes_kpi(tmp_path):
    (tmp_path / "junit.xml").write_text(JUNIT.replace("<skipped message=\"x\"/>", "").replace("<failure message=\"boom\"/>", ""))
    (tmp_path / "coverage.json").write_text(json.dumps({"totals": {"percent_covered": 97.5}}))
    (tmp_path / "m.manifest").write_text("# c\ntests.unit.test_a::test_one\n")
    out = kpi.main(tmp_path / "junit.xml", tmp_path / "coverage.json", tmp_path / "m.manifest", tmp_path / "kpi.json", shas_ok=True)
    assert out["coverage_lines"] == 97.5 and json.loads((tmp_path / "kpi.json").read_text())["status"] == "met"
    assert out["suites"]["unit"] == 1


def test_acceptance_hashes_check(tmp_path):
    f = tmp_path / "t.py"; f.write_text("x")
    import hashlib
    good = tmp_path / "ok.sha256"; good.write_text(f"{hashlib.sha256(b'x').hexdigest()}  t.py\n")
    bad = tmp_path / "bad.sha256"; bad.write_text("0" * 64 + "  t.py\n")
    assert kpi.hashes_ok(good, tmp_path) is True and kpi.hashes_ok(bad, tmp_path) is False
    assert kpi.hashes_ok(tmp_path / "nope.sha256", tmp_path) is False


def test_kpi_paths_default_and_safe_tag(tmp_path):
    d = kpi.paths(tmp_path, ["kpi"]); assert d[3] == tmp_path / "var/kpi.json" and d[0] == tmp_path / "var/junit.xml"
    s = kpi.paths(tmp_path, ["kpi", "safe"]); assert s[3] == tmp_path / "var/kpi.safe.json" and s[1] == tmp_path / "var/coverage.safe.json"
