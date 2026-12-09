import pathlib, subprocess, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest, yaml


def _git(d, *a):
    return subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def fxrepo(tmp_path):
    """Tiny real git repo: F1 (probe 'up') changes between c1 and c2; F2 added in c2. Manifests carry PASS rows."""
    r = tmp_path / "repo"; r.mkdir()
    _git(r, "init", "-q", "-b", "main"); _git(r, "config", "user.email", "t@t"); _git(r, "config", "user.name", "t")
    (r / "src").mkdir(); (r / "t").mkdir(); (r / "regression").mkdir()
    (r / "src/f.ts").write_text('export function up(x: unknown): unknown { return typeof x === "string" ? x.toUpperCase() : x; }\n')
    (r / "t/f.feature").write_text("Feature: f\n")
    (r / "regression/MVP-1.manifest").write_text("T1 | t/f.feature:1 | @mvp | up | PASS\n")
    _git(r, "add", "-A"); _git(r, "commit", "-qm", "c1"); c1 = _git(r, "rev-parse", "HEAD")
    (r / "src/f.ts").write_text('export function up(x: unknown): unknown { return typeof x === "string" ? x.trim().toUpperCase() : x; }\n')
    (r / "src/g.ts").write_text("export const g = 1;\n")
    (r / "regression/MVP-2.manifest").write_text("T1 | t/f.feature:1 | @mvp | up | PASS\nT2 | t/f.feature:1 | @mvp2 | g | PASS\n")
    _git(r, "add", "-A"); _git(r, "commit", "-qm", "c2"); c2 = _git(r, "rev-parse", "HEAD")
    gold = tmp_path / "golden"; gold.mkdir()
    import hashlib
    txt = '" a"\n"b"\n{"ts": "2026-01-01T00:00:00Z"}\n'
    (gold / "inputs.jsonl").write_text(txt)
    (gold / "dataset.yaml").write_text(f"version: v1\nsha256: {hashlib.sha256(txt.encode()).hexdigest()}\nvolatile: [ts]\n")
    exp = tmp_path / "exp.yaml"; exp.write_text('diffs:\n  - {index: 0, function: up, old: " A", new: "A"}\n')
    cfgp = tmp_path / "o.yaml"
    cfgp.write_text(yaml.safe_dump({
        "release": {"store": "file", "file_dir": str(tmp_path / "events"), "var_dir": str(tmp_path / "rv")},
        "paths": {"var_dir": str(tmp_path / "var")},
        "limiter": {"lock_dir": str(tmp_path / "locks"), "wait_s": 30, "poll_s": 1},
        "repos": [{"slug": "fx", "repo": "o/fx", "enabled": True, "mirror": str(r), "test_runner": "manifest",
                   "features": {"F1": {"paths": ["src/f.ts"], "probe": {"module": "src/f.ts", "functions": ["up"]}, "golden": str(gold)},
                                "F2": {"paths": ["src/g.ts"]}}}]}))
    bf = tmp_path / "bf.yaml"
    bf.write_text(yaml.safe_dump({"repo": "fx", "entries": [
        {"pr": 1, "commit": c1, "ts": "2026-12-06T05:00:00Z", "actor": "backfill", "mvp": "MVP-1",
         "features": [{"id": "F1", "change": "added", "tests": ["T1"], "paths": ["src/f.ts"]}]},
        {"pr": 2, "commit": c2, "ts": "2026-12-08T05:00:00Z", "actor": "backfill", "mvp": "MVP-2",
         "features": [{"id": "F1", "change": "changed", "tests": ["T1"], "paths": ["src/f.ts"], "expected_diff": str(exp)},
                      {"id": "F2", "change": "added", "tests": ["T2"], "paths": ["src/g.ts"]}]}]}))
    class FX: pass
    fx = FX(); fx.root, fx.repo, fx.c1, fx.c2, fx.cfg_path, fx.backfill, fx.expected = tmp_path, r, c1, c2, cfgp, bf, exp
    return fx
