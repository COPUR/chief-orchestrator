import pathlib, subprocess

POLICY = {
    "suites": {
        "unit": {"globs": ["tests/unit/**/*.test.ts"], "kind": "vitest"},
        "functional": {"globs": ["features/**/*.feature"], "kind": "gherkin"},
        "integration": {"globs": ["tests/integration/**/*.test.ts"], "kind": "vitest"},
    },
    "manifest_glob": "regression/*.manifest",
    "impl_globs": ["src/**"],
    "coverage": {"threshold_lines": 85.0, "config_files": ["vitest.config.ts"]},
    "paths_deny": [".github/workflows/**"],
    "ci": {"test_first_check": "Test-First Evidence"},
}
KPIS = [{"name": "line coverage", "measure": "coverage_lines", "op": ">=", "target": 85.0},
        {"name": "inherited tests missing", "measure": "inherited_missing", "op": "==", "target": 0}]
MANIFEST = ("# Coverage: 90.00% Lines (90/100)\n[bdd_scenarios_cumulative]\n"
            "T1 | tests/unit/a.test.ts | @mvp | adds | PASS\nT2 | tests/unit/a.test.ts | @mvp | adds zero | PASS\n"
            "F1 | features/a.feature:3 | @mvp | operator adds | PASS\n")


def sh(r, *a):
    return subprocess.run(["git", *a], cwd=r, check=True, text=True, capture_output=True).stdout.strip()


def put(r, files):
    for p, c in files.items():
        f = pathlib.Path(r) / p
        if c is None:
            f.unlink()
        else:
            f.parent.mkdir(parents=True, exist_ok=True); f.write_text(c)


def make_repo(tmp_path):
    r = tmp_path / "fx"; r.mkdir()
    sh(r, "init", "-q", "-b", "main"); sh(r, "config", "user.email", "t@x.invalid"); sh(r, "config", "user.name", "t")
    put(r, {"src/a.ts": "export const a = (x: number) => x + 1;\n",
            "tests/unit/a.test.ts": "it('adds', () => {});\nit('adds zero', () => {});\n",
            "tests/integration/i.test.ts": "it('api', () => {});\n",
            "features/a.feature": "Feature: a\n  @mvp\n  Scenario: operator adds\n    Given x\n",
            "vitest.config.ts": "export default { test: { coverage: { exclude: ['node_modules/**'] } } };\n",
            "regression/MVP-1.manifest": MANIFEST})
    sh(r, "add", "-A"); sh(r, "commit", "-qm", "base")
    return r


def branch(r, name, *commits):
    """commits: list of {path: content-or-None}; returns head sha."""
    sh(r, "checkout", "-q", "-b", name, "main")
    for i, files in enumerate(commits):
        put(r, files); sh(r, "add", "-Af"); sh(r, "commit", "-qm", f"{name}-{i}")
    return sh(r, "rev-parse", "HEAD")
