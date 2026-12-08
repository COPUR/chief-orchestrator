import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
from orchestrator import gates
from orchestrator.mask import mask


def test_glob_double_star():
    assert gates.glob_match("nodejs/tests/features/den/a.feature", "nodejs/tests/features/**/*.feature")
    assert gates.glob_match("nodejs/tests/features/a.feature", "nodejs/tests/features/**/*.feature")
    assert not gates.glob_match("nodejs/src/a.ts", "nodejs/tests/**")


def test_vitest_count_and_skips():
    src = "it('a', ()=>{});\ntest(\"b\", ()=>{});\nit.skip('c', ()=>{});\nxit('d')\ndescribe.skip('e')\n"
    names, skips = gates.parse_tests(src, "vitest")
    assert "a" in names and "b" in names
    assert skips >= 3


def test_gherkin_count_and_skip_tags():
    src = "Feature: f\n  @wip\n  Scenario: one\n  Scenario Outline: two <x>\n"
    names, skips = gates.parse_tests(src, "gherkin")
    assert names == ["one", "two <x>"] and skips == 1


def test_manifest_parse():
    txt = "# Coverage: 90.77% Lines (1/2)\nDEN-1 | a.feature:3 | @mvp | name one | PASS\nDEN-2 | b.ts | @x | two | FAIL\n"
    m = gates.parse_manifest(txt)
    assert m["coverage_lines"] == 90.77
    assert [r["id"] for r in m["rows"]] == ["DEN-1", "DEN-2"]
    assert m["pass_ratio"] == 0.5


def test_pragma_detection():
    assert gates.added_ignore_pragmas("+/* v8 ignore next */\n+x\n-/* istanbul ignore */\n") == 1
    assert gates.added_ignore_pragmas("+ # pragma: no cover\n") == 1


def test_kpi_eval():
    ok, rows = gates.eval_kpis([{"name": "c", "measure": "coverage_lines", "op": ">=", "target": 85}], {"coverage_lines": 90})
    assert ok == "met" and rows[0]["value"] == 90


def test_mask():
    s = mask("token github_pat_" + "a" * 82 + " and ghp_" + "b" * 36 + " password=hunter2")
    assert "aaaa" not in s and "bbbb" not in s and "hunter2" not in s


def test_manifest_frozen_rows_not_in_pass_ratio():
    txt = "A | a.feature:1 | @x | one | PASS\nB | a.feature:2 | @x | two | FROZEN_SKIP\n"
    m = gates.parse_manifest(txt)
    assert m["pass_ratio"] == 1.0 and m["frozen"] == 1


def test_env_example_is_not_secret_file():
    assert not gates.is_secret_file("nodejs/.env.example")
    assert gates.is_secret_file("nodejs/.env") and gates.is_secret_file("tokens.env") and gates.is_secret_file("k/id_rsa")


def test_review_verdict_parsing():
    from orchestrator.reviews import verdict
    assert verdict("**[technology-architect] VERDICT: APPROVED** (head x) ... rejects bad tokens") == ("technology", "APPROVE")
    assert verdict("[cicd-devsecops-agent] **VERDICT: APPROVE** (SHA x)") == ("cicd-devsecops", "APPROVE")
    assert verdict("[application-architect] **VERDICT: REQUEST_CHANGES**") == ("application", "REQUEST_CHANGES")
    assert verdict("looks fine") == (None, None)
