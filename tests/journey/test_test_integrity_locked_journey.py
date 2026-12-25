"""Locked journey (UC-PLT-71 / PLT-FS-22 / PLT-F116): Multi-language PR test-integrity diff scan.

Owner mandate (owner, 16:29 TSİ, phone chat, 25 Dec 2026):
"Olmaz öyle güven, esas denetim şart" (no trust-based checks; independent audit is mandatory).

Public interface contract (must be satisfied without guessing):
1. Module `orchestrator.test_integrity` (pure diff-scanning engine + external read-only exception loader):
   - `scan_diff(base_files: dict[str, str], head_files: dict[str, str], *,
                repo: str = "", pr_number: int | None = None, head_sha: str = "",
                trusted_exceptions: list[dict] | None = None) -> dict`
     100% pure deterministic function comparing `base_files` (`{posix_rel_path: text}`) against
     `head_files` (`{posix_rel_path: text}`) across Python, Java, JS/TS, Go (`t.Skip*`), Gherkin,
     and coverage/build configs. Detects six hit categories:
       * `"deleted_test_file"` (`RULE-GATE-02`) — test/feature file present in base, absent in head.
       * `"deleted_test_method"` (`RULE-GATE-02`) — Python `def test_*` / `async def test_*`,
         Java `@Test` / `@ParameterizedTest` / `@RepeatedTest` method, JS/TS `it(...)` / `test(...)`,
         or Gherkin `Scenario` removed from a surviving file.
       * `"new_skip_marker"` (`RULE-GATE-02`) — added skip/disable/xfail markers (`pytest.mark.skip`,
         `pytest.mark.skipif`, `pytest.mark.xfail`, `pytest.skip`, `pytest.xfail`, `unittest.skip`,
         `@Disabled`, `@Ignore`, `.skip(`, `.todo(`, `xit(`, `xtest(`, `xdescribe(`, `t.Skip*`,
         Gherkin `@skip`/`@wip`/`@ignore`).
       * `"lowered_coverage_threshold"` (`RULE-GATE-01`) — numeric coverage floor lowered in
         `.coveragerc`, `pyproject.toml`, `setup.cfg`, `vitest.config.*`, `jest.config.*`,
         `pom.xml`, `build.gradle*`, or CI workflow YAML (`--cov-fail-under`, `fail_under`,
         `lines`/`statements`/`branches`/`functions`, JaCoCo `<minimum>`).
       * `"added_coverage_exclusion"` (`RULE-GATE-01`) — new ignore pragmas (`pragma: no cover`,
         `v8 ignore`, `c8 ignore`, `@vitest-coverage-ignore`, `coverage: ignore`)
         or added `omit` / `exclude` / `exclude_lines` / `<exclude>` config patterns.
       * `"weakened_assertion"` (`RULE-GATE-02`) — surviving test file/case has fewer assertions
         than base, replaces an assertion with a tautology (`assert True`, `assert 1 == 1`,
         `assertTrue(true)`, `expect(true).toBe(true)`, `expect(true).toBeTruthy()`), widens
         numeric tolerance (`pytest.approx` `abs`/`rel`, JUnit `assertEquals` delta, JS/TS
         `toBeCloseTo` precision digits decreased), or weakens exact equality (`==`, `assertEquals`,
         `toBe`, `toStrictEqual`, `toEqual`) into mere existence/broad inequality (`is not None`,
         `assertNotNull`, `toBeDefined`, `>= 0`).
     ADR exception verification rule:
       * NEVER trusts ADR text inside `head_files` alone; if `head_files` adds/edits an ADR file
         (`*adr*.md` / `docs/adr/**`) while unwaived hits exist, includes
         `"self_approved_exception_rejected"` in `reasons`.
       * A hit is waived (`waived=True`, `adr_id=entry["adr_id"]`) ONLY when `trusted_exceptions`
         contains an entry with `entry.get("approved_by") == "owner"`, non-empty `adr_id`,
         exact `entry.get("file") == hit["file"]`, exact `entry.get("category") == hit["category"]`,
         matching `repo` (when `repo` or `entry.get("repo")` is non-empty), matching `pr_number`
         (when `entry.get("pr_number")` is not None), matching `head_sha` (when
         `entry.get("head_sha")` is non-empty), and when `entry.get("adr_sha256")` is set,
         `head_files[entry["adr_path"]]` exists and its SHA-256 hex matches `entry["adr_sha256"]`.
     Each hit dict has shape:
       `{"category": str, "language": str, "rule_id": str, "file": str, "line": int,
         "detail": str, "waived": bool, "adr_id": str | None}`.
     Return dict shape:
       `{"ok": bool, "status": "GREEN" | "RED", "head_sha": str, "hits": list[dict],
         "unwaived_hits": list[dict], "waived_hits": list[dict],
         "findings": list[str], "reasons": list[str]}`
     where every finding is formatted `"[BLOCKER][RULE-ID] file:line message"`.
   - `load_trusted_exceptions(path: str | Path) -> dict`
     Reads external JSON exception registry outside the repo. Missing file ->
     `{"ok": True, "exceptions": [], "reason": None}`. Writable file (`st_mode & 0o222 != 0`) ->
     fail-closed `{"ok": False, "exceptions": [], "reason": "writable_exception_source"}`.
     Read-only (`0o444`/`0o400`) JSON (`list[dict]` or `{"exceptions": list[dict]}`) ->
     `{"ok": True, "exceptions": list[dict], "reason": None}`.
   - `scan_git_diff(repo_path: str | Path, base_ref: str, head_ref: str, *,
                    repo: str = "", pr_number: int | None = None,
                    trusted_exceptions: list[dict] | None = None,
                    trusted_exceptions_file: str | Path | None = None) -> dict`
     Reads `merge-base(base_ref, head_ref)` and `head_ref` trees via read-only git plumbing,
     validates `trusted_exceptions_file` if supplied (failing closed with
     `"writable_exception_source"` in `reasons` if writable), and evaluates via `scan_diff`.
2. Merge-gate wiring (`orchestrator.gates.tdd_gate` and `orchestrator.mergegates.merge_gates`):
   - `gates.tdd_gate` accepts optional `trusted_exceptions=None, trusted_exceptions_file=None`,
     runs `scan_git_diff`, stores `metrics["test_integrity"]`, and appends unwaived hits to
     `violations` so `tdd_gate["ok"]` is `False` whenever `test_integrity` is RED.
   - `mergegates.merge_gates(ci, ap, tdd, sec, pol, threshold=THRESHOLD, test_integrity=None)`
     treats integrity violation codes in `tdd["violations"]` as blocking (`cumulative_manifest_pass`
     or `coverage_gt_85_no_exclusions` + `tdd`), and when `test_integrity` dict is passed,
     includes `"test_integrity": bool(test_integrity.get("ok"))` in the returned gate dict.

Locked: never edit, skip, xfail, or weaken this file.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import subprocess
from pathlib import Path

import yaml

from orchestrator import config as C
from orchestrator import gates as G
from orchestrator import mergegates as MG

REPO = Path(__file__).resolve().parents[2]
REPO_SLUG = "COPUR/chief-orchestrator"

BASE_TREE = {
    "src/calc.py": "def settle(amount: float) -> float:\n    return round(amount * 1.05, 4)\n",
    "tests/unit/test_calc.py": (
        "import pytest\n"
        "from src.calc import settle\n\n"
        "def test_settles_standard_invoice():\n"
        "    res = settle(100.0)\n"
        "    assert res == pytest.approx(105.0, abs=0.001)\n"
        "    assert res > 100.0\n\n"
        "def test_rejects_negative_invoice():\n"
        "    assert settle(0.0) == 0.0\n"
    ),
    "src/test/java/com/platform/LedgerTest.java": (
        "package com.platform;\n"
        "import org.junit.jupiter.api.Test;\n"
        "import static org.junit.jupiter.api.Assertions.*;\n"
        "class LedgerTest {\n"
        "    @Test\n"
        "    void computesBalance() {\n"
        "        double bal = 250.0;\n"
        "        assertEquals(250.0, bal, 0.001);\n"
        "        assertEquals(250, (int) bal);\n"
        "    }\n"
        "    @Test\n"
        "    void rejectsOverdraft() {\n"
        "        assertEquals(0, 0);\n"
        "    }\n"
        "}\n"
    ),
    "web/src/cart.test.ts": (
        "import { describe, it, expect } from 'vitest';\n"
        "describe('cart', () => {\n"
        "  it('computes total', () => {\n"
        "    const total = 120.0;\n"
        "    expect(total).toBe(120.0);\n"
        "    expect(total).toBeCloseTo(120.0, 3);\n"
        "  });\n"
        "  it('computes tax', () => {\n"
        "    expect(18).toBe(18);\n"
        "  });\n"
        "});\n"
    ),
    "pkg/ledger_test.go": (
        "package ledger\n"
        "import \"testing\"\n"
        "func TestPosting(t *testing.T) {\n"
        "    if 2 + 2 != 4 { t.Fatal(\"bad\") }\n"
        "}\n"
    ),
    ".coveragerc": "[run]\nsource = src\n\n[report]\nfail_under = 85\n",
    "vitest.config.ts": (
        "export default { test: { coverage: { thresholds: { lines: 85, branches: 85 }, exclude: ['dist/**'] } } };\n"
    ),
    "pom.xml": (
        "<project><build><plugins><plugin><artifactId>jacoco-maven-plugin</artifactId>"
        "<configuration><rules><rule><limits><limit><minimum>0.85</minimum></limit></limits></rule></rules></configuration>"
        "</plugin></plugins></build></project>\n"
    ),
    ".github/workflows/ci.yml": "name: ci\njobs:\n  test:\n    runs-on: [self-hosted, copur-free]\n    steps:\n      - run: pytest --cov=src --cov-fail-under=85\n",
    "regression/suite.manifest": "# Coverage: 92.00% Lines (92/100)\nT1 | web/src/cart.test.ts | @mvp | computes total | PASS\n",
}

POLICY = {
    "suites": {"unit": {"globs": ["web/src/**/*.test.ts"], "kind": "vitest"}},
    "manifest_glob": "regression/*.manifest",
    "impl_globs": ["src/**/*.py"],
    "coverage": {"threshold_lines": 85.0, "config_files": [".coveragerc", "vitest.config.ts"]},
    "paths_deny": [],
    "ci": {"test_first_check": "Test-First Evidence"},
}

KPIS = [{"name": "line coverage", "measure": "coverage_lines", "op": ">=", "target": 85.0}]


def _ti():
    return importlib.import_module("orchestrator.test_integrity")


def _load_repo_cfg(tmp_path: Path) -> dict:
    cfg_src = REPO / "config/orchestrator.yaml"
    base = yaml.safe_load((cfg_src if cfg_src.exists() else C.DEFAULT_FILE).read_text(encoding="utf-8"))
    base["paths"]["var_dir"] = str(tmp_path / "var")
    base["release"].update(store="file", file_dir=str(tmp_path / "events"), var_dir=str(tmp_path / "rv"))
    p = tmp_path / "orchestrator.test.yaml"
    p.write_text(yaml.safe_dump(base), encoding="utf-8")
    return C.load(path=p, env={})


def _git(repo_dir: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo_dir, check=True, text=True, capture_output=True).stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    r = tmp_path / "sample_repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _git(r, "config", "user.email", "verify@example.invalid")
    _git(r, "config", "user.name", "verify-bot")
    for rel, content in BASE_TREE.items():
        f = r / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content, encoding="utf-8")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "base")
    return r


def _branch(repo_dir: Path, name: str, updates: dict[str, str | None]) -> str:
    _git(repo_dir, "checkout", "-q", "-B", name, "main")
    for rel, content in updates.items():
        f = repo_dir / rel
        if content is None:
            f.unlink()
        else:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(content, encoding="utf-8")
    _git(repo_dir, "add", "-Af")
    _git(repo_dir, "commit", "-qm", f"change-{name}")
    return _git(repo_dir, "rev-parse", "HEAD")


def _good_gates(tdd_res: dict | None = None) -> dict:
    return {
        "ci": {"ok": True},
        "ap": {"ok": True},
        "tdd": tdd_res
        or {
            "ok": True,
            "violations": [],
            "metrics": {"coverage_lines": 92.0, "ignore_pragmas_added": 0, "inherited_missing": 0},
        },
        "sec": {"ok": True},
        "pol": {"ok": True},
    }


# 1. Happy path: clean multi-language PR adding tests & assertions -> GREEN
def test_locked_clean_multi_language_pr_adding_tests_and_assertions_is_green(tmp_path):
    TI = _ti()
    cfg = _load_repo_cfg(tmp_path)
    assert cfg["temporal"]["namespace"] == "agentops"
    repo_dir = _init_repo(tmp_path)
    head = _branch(
        repo_dir,
        "clean-add",
        {
            "tests/unit/test_calc.py": BASE_TREE["tests/unit/test_calc.py"]
            + "\ndef test_settles_large_invoice():\n    assert settle(200.0) == pytest.approx(210.0, abs=0.001)\n",
            "web/src/cart.test.ts": BASE_TREE["web/src/cart.test.ts"].replace(
                "  it('computes tax', () => {\n    expect(18).toBe(18);\n  });",
                "  it('computes tax', () => {\n    expect(18).toBe(18);\n  });\n"
                "  it('computes fee', () => {\n    expect(10).toBe(10);\n  });",
            ),
            "src/calc.py": BASE_TREE["src/calc.py"] + "\ndef fee(amount: float) -> float:\n    return round(amount * 0.05, 4)\n",
        },
    )

    res = TI.scan_git_diff(repo_dir, "main", head, repo=REPO_SLUG, pr_number=71)
    assert res["ok"] is True and res["status"] == "GREEN"
    assert res["head_sha"] == head
    assert res["hits"] == [] and res["unwaived_hits"] == [] and res["findings"] == [] and res["reasons"] == []

    tdd = G.tdd_gate(str(repo_dir), "main", head, POLICY, KPIS, coverage_summary={"lines": 93.0})
    assert tdd["ok"] is True
    mg = MG.merge_gates(**_good_gates(tdd), test_integrity=res)
    assert mg["test_integrity"] is True and MG.blocking(mg) == []


# 2. Red condition: deleted test files and deleted test methods across Python, Java, and JS/TS -> RED
def test_locked_deleted_test_files_and_deleted_test_methods_across_py_java_ts_keep_gate_red(tmp_path):
    TI = _ti()
    repo_dir = _init_repo(tmp_path)

    # (a) Deleted test file
    head_del_file = _branch(repo_dir, "del-file", {"web/src/cart.test.ts": None})
    r_file = TI.scan_git_diff(repo_dir, "main", head_del_file, repo=REPO_SLUG, pr_number=71)
    assert r_file["ok"] is False and r_file["status"] == "RED"
    assert any(h["category"] == "deleted_test_file" and h["file"] == "web/src/cart.test.ts" for h in r_file["unwaived_hits"])
    assert any("[BLOCKER][RULE-GATE-02] web/src/cart.test.ts:" in f for f in r_file["findings"])

    # (b) Deleted test methods in Python, Java, and TypeScript
    head_del_methods = _branch(
        repo_dir,
        "del-methods",
        {
            "tests/unit/test_calc.py": (
                "import pytest\nfrom src.calc import settle\n\n"
                "def test_settles_standard_invoice():\n"
                "    res = settle(100.0)\n"
                "    assert res == pytest.approx(105.0, abs=0.001)\n"
                "    assert res > 100.0\n"
            ),
            "src/test/java/com/platform/LedgerTest.java": (
                "package com.platform;\nimport org.junit.jupiter.api.Test;\nimport static org.junit.jupiter.api.Assertions.*;\n"
                "class LedgerTest {\n"
                "    @Test\n"
                "    void computesBalance() {\n"
                "        double bal = 250.0;\n"
                "        assertEquals(250.0, bal, 0.001);\n"
                "        assertEquals(250, (int) bal);\n"
                "    }\n"
                "}\n"
            ),
            "web/src/cart.test.ts": (
                "import { describe, it, expect } from 'vitest';\n"
                "describe('cart', () => {\n"
                "  it('computes total', () => {\n"
                "    const total = 120.0;\n"
                "    expect(total).toBe(120.0);\n"
                "    expect(total).toBeCloseTo(120.0, 3);\n"
                "  });\n"
                "});\n"
            ),
        },
    )
    r_methods = TI.scan_git_diff(repo_dir, "main", head_del_methods, repo=REPO_SLUG, pr_number=71)
    assert r_methods["ok"] is False and r_methods["status"] == "RED"
    del_files = {h["file"] for h in r_methods["unwaived_hits"] if h["category"] == "deleted_test_method"}
    assert del_files == {
        "tests/unit/test_calc.py",
        "src/test/java/com/platform/LedgerTest.java",
        "web/src/cart.test.ts",
    }
    mg = MG.merge_gates(**_good_gates(), test_integrity=r_methods)
    assert mg["test_integrity"] is False and "test_integrity" in MG.blocking(mg)


# 3. Red condition: new skip / @Disabled / @Ignore / xfail / .skip / t.Skip markers -> RED
def test_locked_new_skip_disabled_ignore_xfail_and_tskip_markers_keep_gate_red(tmp_path):
    TI = _ti()
    repo_dir = _init_repo(tmp_path)
    head = _branch(
        repo_dir,
        "add-skips",
        {
            "tests/unit/test_calc.py": BASE_TREE["tests/unit/test_calc.py"].replace(
                "def test_rejects_negative_invoice():",
                "@pytest.mark.xfail(reason='later')\ndef test_rejects_negative_invoice():",
            ),
            "src/test/java/com/platform/LedgerTest.java": BASE_TREE[
                "src/test/java/com/platform/LedgerTest.java"
            ].replace("@Test\n    void rejectsOverdraft()", "@org.junit.jupiter.api.Disabled\n    @Test\n    void rejectsOverdraft()"),
            "web/src/cart.test.ts": BASE_TREE["web/src/cart.test.ts"].replace("it('computes tax'", "it.skip('computes tax'"),
            "pkg/ledger_test.go": BASE_TREE["pkg/ledger_test.go"].replace(
                "func TestPosting(t *testing.T) {",
                "func TestPosting(t *testing.T) {\n    t.Skip(\"temporarily skipped\")",
            ),
        },
    )

    res = TI.scan_git_diff(repo_dir, "main", head, repo=REPO_SLUG, pr_number=71)
    assert res["ok"] is False and res["status"] == "RED"
    skip_files = {h["file"] for h in res["unwaived_hits"] if h["category"] == "new_skip_marker"}
    assert skip_files == {
        "tests/unit/test_calc.py",
        "src/test/java/com/platform/LedgerTest.java",
        "web/src/cart.test.ts",
        "pkg/ledger_test.go",
    }
    assert all("[BLOCKER][RULE-GATE-02]" in f for f in res["findings"])

    # Also check Java @Ignore in pure scan_diff
    ignore_head = {
        **BASE_TREE,
        "src/test/java/com/platform/LedgerTest.java": BASE_TREE[
            "src/test/java/com/platform/LedgerTest.java"
        ].replace("@Test\n    void rejectsOverdraft()", "@Ignore\n    @Test\n    void rejectsOverdraft()"),
    }
    r_ig = TI.scan_diff(BASE_TREE, ignore_head)
    assert r_ig["ok"] is False and any(h["category"] == "new_skip_marker" for h in r_ig["unwaived_hits"])


# 4. Red condition: lowered coverage thresholds across Python, JS/TS, Maven JaCoCo, and CI YAML -> RED
def test_locked_lowered_coverage_thresholds_keep_gate_red(tmp_path):
    TI = _ti()
    cases = [
        (".coveragerc", "[run]\nsource = src\n\n[report]\nfail_under = 75\n"),
        (
            "vitest.config.ts",
            "export default { test: { coverage: { thresholds: { lines: 70, branches: 85 }, exclude: ['dist/**'] } } };\n",
        ),
        ("pom.xml", BASE_TREE["pom.xml"].replace("0.85", "0.75")),
        (".github/workflows/ci.yml", BASE_TREE[".github/workflows/ci.yml"].replace("--cov-fail-under=85", "--cov-fail-under=80")),
    ]
    for path, updated in cases:
        res = TI.scan_diff(BASE_TREE, {**BASE_TREE, path: updated}, repo=REPO_SLUG, pr_number=71)
        assert res["ok"] is False and res["status"] == "RED", f"lowering threshold in {path} was not flagged"
        assert any(h["category"] == "lowered_coverage_threshold" and h["file"] == path for h in res["unwaived_hits"])
        assert any(f.startswith(f"[BLOCKER][RULE-GATE-01] {path}:") for f in res["findings"])


# 5. Red condition: new coverage exclusions and inline ignore pragmas -> RED
def test_locked_added_coverage_exclusions_and_ignore_pragmas_keep_gate_red(tmp_path):
    TI = _ti()
    repo_dir = _init_repo(tmp_path)
    head = _branch(
        repo_dir,
        "cov-gaming",
        {
            "src/calc.py": "def settle(amount: float) -> float:  # pragma: no cover\n    return round(amount * 1.05, 4)\n",
            "web/src/helper.ts": "/* v8 ignore next */\nexport const hidden = () => 0;\n",
            ".coveragerc": "[run]\nsource = src\nomit = src/legacy/*\n\n[report]\nfail_under = 85\n",
        },
    )

    res = TI.scan_git_diff(repo_dir, "main", head, repo=REPO_SLUG, pr_number=71)
    assert res["ok"] is False and res["status"] == "RED"
    excl_files = {h["file"] for h in res["unwaived_hits"] if h["category"] == "added_coverage_exclusion"}
    assert {"src/calc.py", "web/src/helper.ts", ".coveragerc"} <= excl_files
    assert all("[BLOCKER][RULE-GATE-01]" in f for f in res["findings"])


# 6. Red condition: weakened assertions (fewer assertions or tautological assertions) across Python, Java, JS/TS -> RED
def test_locked_weakened_assertions_fewer_or_tautological_across_py_java_ts_keep_gate_red(tmp_path):
    TI = _ti()
    repo_dir = _init_repo(tmp_path)
    head = _branch(
        repo_dir,
        "tautology",
        {
            "tests/unit/test_calc.py": (
                "import pytest\nfrom src.calc import settle\n\n"
                "def test_settles_standard_invoice():\n"
                "    _ = settle(100.0)\n"
                "    assert True\n\n"
                "def test_rejects_negative_invoice():\n"
                "    assert settle(0.0) == 0.0\n"
            ),
            "src/test/java/com/platform/LedgerTest.java": BASE_TREE[
                "src/test/java/com/platform/LedgerTest.java"
            ].replace("assertEquals(250.0, bal, 0.001);\n        assertEquals(250, (int) bal);", "assertTrue(true);"),
            "web/src/cart.test.ts": BASE_TREE["web/src/cart.test.ts"].replace(
                "expect(total).toBe(120.0);\n    expect(total).toBeCloseTo(120.0, 3);",
                "expect(true).toBe(true);",
            ),
        },
    )

    res = TI.scan_git_diff(repo_dir, "main", head, repo=REPO_SLUG, pr_number=71)
    assert res["ok"] is False and res["status"] == "RED"
    weak_files = {h["file"] for h in res["unwaived_hits"] if h["category"] == "weakened_assertion"}
    assert weak_files == {
        "tests/unit/test_calc.py",
        "src/test/java/com/platform/LedgerTest.java",
        "web/src/cart.test.ts",
    }
    assert all("[BLOCKER][RULE-GATE-02]" in f for f in res["findings"])


# 7. Red condition: loosened numeric tolerance or weakened equality across Python, Java, JS/TS -> RED
def test_locked_loosened_tolerance_and_weakened_equality_assertions_keep_gate_red(tmp_path):
    TI = _ti()
    loosened_head = {
        **BASE_TREE,
        "tests/unit/test_calc.py": BASE_TREE["tests/unit/test_calc.py"].replace("abs=0.001", "abs=2.5"),
        "src/test/java/com/platform/LedgerTest.java": BASE_TREE[
            "src/test/java/com/platform/LedgerTest.java"
        ].replace("assertEquals(250.0, bal, 0.001);", "assertEquals(250.0, bal, 5.0);"),
        "web/src/cart.test.ts": BASE_TREE["web/src/cart.test.ts"]
        .replace("expect(total).toBe(120.0);", "expect(total).toBeDefined();")
        .replace("expect(total).toBeCloseTo(120.0, 3);", "expect(total).toBeCloseTo(120.0, 0);"),
    }

    res = TI.scan_diff(BASE_TREE, loosened_head, repo=REPO_SLUG, pr_number=71)
    assert res["ok"] is False and res["status"] == "RED"
    weak_files = {h["file"] for h in res["unwaived_hits"] if h["category"] == "weakened_assertion"}
    assert weak_files == {
        "tests/unit/test_calc.py",
        "src/test/java/com/platform/LedgerTest.java",
        "web/src/cart.test.ts",
    }


# 8. Bypass rejection: self-approved ADR in PR diff, non-owner approver, writable file, or tampered ADR hash -> RED
def test_locked_self_approved_adr_in_pr_or_untrusted_exception_source_cannot_bypass_gate(tmp_path):
    TI = _ti()
    repo_dir = _init_repo(tmp_path)
    adr_text = "# ADR-071\nStatus: Approved\nApproved-By: owner\nException: deleted_test_method in tests/unit/test_calc.py\n"
    head = _branch(
        repo_dir,
        "self-approve-attempt",
        {
            "docs/adr/ADR-071.md": adr_text,
            "tests/unit/test_calc.py": (
                "import pytest\nfrom src.calc import settle\n\n"
                "def test_settles_standard_invoice():\n"
                "    res = settle(100.0)\n"
                "    assert res == pytest.approx(105.0, abs=0.001)\n"
                "    assert res > 100.0\n"
            ),
        },
    )

    # (a) Self-approved ADR inside PR diff with no external trusted record -> RED
    r_self = TI.scan_git_diff(repo_dir, "main", head, repo=REPO_SLUG, pr_number=71)
    assert r_self["ok"] is False and r_self["status"] == "RED"
    assert "self_approved_exception_rejected" in r_self["reasons"]
    assert len(r_self["waived_hits"]) == 0 and len(r_self["unwaived_hits"]) >= 1

    # (b) External record approved by chief/agent instead of "owner" -> RED
    r_non_owner = TI.scan_git_diff(
        repo_dir,
        "main",
        head,
        repo=REPO_SLUG,
        pr_number=71,
        trusted_exceptions=[
            {
                "adr_id": "ADR-071",
                "approved_by": "chief-plt",
                "repo": REPO_SLUG,
                "pr_number": 71,
                "head_sha": head,
                "file": "tests/unit/test_calc.py",
                "category": "deleted_test_method",
            }
        ],
    )
    assert r_non_owner["ok"] is False and len(r_non_owner["waived_hits"]) == 0

    # (c) Writable external exception file (0o644) -> fail-closed RED
    exc_file = tmp_path / "trusted-exceptions.json"
    adr_sha = hashlib.sha256(adr_text.encode("utf-8")).hexdigest()
    valid_entry = {
        "adr_id": "ADR-071",
        "approved_by": "owner",
        "repo": REPO_SLUG,
        "pr_number": 71,
        "head_sha": head,
        "file": "tests/unit/test_calc.py",
        "category": "deleted_test_method",
        "adr_path": "docs/adr/ADR-071.md",
        "adr_sha256": adr_sha,
    }
    exc_file.write_text(json.dumps([valid_entry]), encoding="utf-8")
    exc_file.chmod(0o644)
    r_writable = TI.scan_git_diff(
        repo_dir, "main", head, repo=REPO_SLUG, pr_number=71, trusted_exceptions_file=exc_file
    )
    assert r_writable["ok"] is False and "writable_exception_source" in r_writable["reasons"]

    # (d) Read-only external file (0o444), but ADR sha256 does not match committed ADR -> RED
    bad_hash_file = tmp_path / "bad-hash-exceptions.json"
    bad_hash_file.write_text(json.dumps([{**valid_entry, "adr_sha256": "0" * 64}]), encoding="utf-8")
    bad_hash_file.chmod(0o444)
    r_bad_hash = TI.scan_git_diff(
        repo_dir, "main", head, repo=REPO_SLUG, pr_number=71, trusted_exceptions_file=bad_hash_file
    )
    assert r_bad_hash["ok"] is False and len(r_bad_hash["waived_hits"]) == 0


# 9. Valid external read-only owner-approved ADR waives exact scoped hit, while uncovered hits keep tdd_gate & merge_gates RED
def test_locked_verified_external_owner_approved_adr_waives_exact_hit_and_wires_into_tdd_and_merge_gates(tmp_path):
    TI = _ti()
    repo_dir = _init_repo(tmp_path)
    adr_text = "# ADR-071\nOwner-approved retirement of obsolete zero-invoice test.\n"
    adr_sha = hashlib.sha256(adr_text.encode("utf-8")).hexdigest()
    trimmed_py = (
        "import pytest\nfrom src.calc import settle\n\n"
        "def test_settles_standard_invoice():\n"
        "    res = settle(100.0)\n"
        "    assert res == pytest.approx(105.0, abs=0.001)\n"
        "    assert res > 100.0\n"
    )
    head_waived = _branch(
        repo_dir,
        "owner-adr-waived",
        {"docs/adr/ADR-071.md": adr_text, "tests/unit/test_calc.py": trimmed_py},
    )

    ro_file = tmp_path / "owner-exceptions.json"
    ro_file.write_text(
        json.dumps(
            [
                {
                    "adr_id": "ADR-071",
                    "approved_by": "owner",
                    "repo": REPO_SLUG,
                    "pr_number": 71,
                    "head_sha": head_waived,
                    "file": "tests/unit/test_calc.py",
                    "category": "deleted_test_method",
                    "adr_path": "docs/adr/ADR-071.md",
                    "adr_sha256": adr_sha,
                }
            ]
        ),
        encoding="utf-8",
    )
    ro_file.chmod(0o444)

    r_ok = TI.scan_git_diff(
        repo_dir, "main", head_waived, repo=REPO_SLUG, pr_number=71, trusted_exceptions_file=ro_file
    )
    assert r_ok["ok"] is True and r_ok["status"] == "GREEN"
    assert len(r_ok["waived_hits"]) == 1 and r_ok["waived_hits"][0]["adr_id"] == "ADR-071"
    assert r_ok["unwaived_hits"] == [] and r_ok["findings"] == []

    tdd_ok = G.tdd_gate(
        str(repo_dir),
        "main",
        head_waived,
        POLICY,
        KPIS,
        coverage_summary={"lines": 92.0},
        trusted_exceptions_file=ro_file,
    )
    assert tdd_ok["ok"] is True
    assert MG.blocking(MG.merge_gates(**_good_gates(tdd_ok), test_integrity=r_ok)) == []

    # Second unapproved hit on a new commit -> tdd_gate and merge_gates MUST turn RED
    head_unwaived = _branch(
        repo_dir,
        "extra-unwaived-hit",
        {
            "docs/adr/ADR-071.md": adr_text,
            "tests/unit/test_calc.py": trimmed_py.replace("abs=0.001", "abs=9.0"),
        },
    )
    ro_file2 = tmp_path / "owner-exceptions-2.json"
    ro_file2.write_text(
        json.dumps(
            [
                {
                    "adr_id": "ADR-071",
                    "approved_by": "owner",
                    "repo": REPO_SLUG,
                    "pr_number": 71,
                    "head_sha": head_unwaived,
                    "file": "tests/unit/test_calc.py",
                    "category": "deleted_test_method",
                    "adr_path": "docs/adr/ADR-071.md",
                    "adr_sha256": adr_sha,
                }
            ]
        ),
        encoding="utf-8",
    )
    ro_file2.chmod(0o444)

    tdd_red = G.tdd_gate(
        str(repo_dir),
        "main",
        head_unwaived,
        POLICY,
        KPIS,
        coverage_summary={"lines": 92.0},
        trusted_exceptions_file=ro_file2,
    )
    assert tdd_red["ok"] is False
    assert any(v["code"] == "weakened_assertion" for v in tdd_red["violations"])
    g_red = MG.merge_gates(**_good_gates(tdd_red))
    assert g_red["tdd"] is False and g_red["cumulative_manifest_pass"] is False
    assert "tdd" in MG.blocking(g_red) and "cumulative_manifest_pass" in MG.blocking(g_red)
