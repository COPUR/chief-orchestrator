"""Functional tests: real foxguard + real 0security sbom (OSV lookup over the network) on planted git fixtures."""
import json, pathlib, subprocess, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import zerosec

ZS = {"enabled": True,
      "foxguard": {"block_severities": ["critical"], "review_severities": ["high"]},
      "sbom": {"block_severities": ["high", "critical"], "block_malicious": True},
      "agent_config": {"block_severities": ["high", "critical"]},
      "decide_cve": {"decider": None}}

LOCK = {"name": "fx", "version": "1.0.0", "lockfileVersion": 3, "requires": True,
        "packages": {"": {"name": "fx", "version": "1.0.0", "dependencies": {"lodash": "4.17.20"}},
                     "node_modules/lodash": {"version": "4.17.20", "resolved": "https://registry.npmjs.org/lodash/-/lodash-4.17.20.tgz"}}}
EMPTY = {"name": "fx", "version": "1.0.0", "lockfileVersion": 3, "requires": True, "packages": {"": {"name": "fx", "version": "1.0.0"}}}


def g(r, *a):
    return subprocess.run(["git", *a], cwd=r, check=True, text=True, capture_output=True).stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    r = tmp_path / "fx"; r.mkdir()
    g(r, "init", "-q", "-b", "main"); g(r, "config", "user.email", "t@x.invalid"); g(r, "config", "user.name", "t")
    (r / "package.json").write_text(json.dumps({"name": "fx", "version": "1.0.0"}))
    (r / "package-lock.json").write_text(json.dumps(EMPTY))
    (r / "ok.js").write_text("exports.add = (a, b) => a + b;\n")
    g(r, "add", "-A"); g(r, "commit", "-qm", "base")
    return r


def commit(r, name, files):
    g(r, "checkout", "-q", "-b", name, "main")
    for p, c in files.items():
        (r / p).parent.mkdir(parents=True, exist_ok=True); (r / p).write_text(c)
    g(r, "add", "-A"); g(r, "commit", "-qm", name)
    return g(r, "rev-parse", "HEAD")


def test_tools_installed():
    assert zerosec.tool_path("foxguard") and zerosec.tool_path("0security")


def test_clean_change_passes(repo):
    h = commit(repo, "clean", {"b.js": "exports.sub = (a, b) => a - b;\n"})
    r = zerosec.scan(str(repo), "main", h, ZS)
    assert r["ok"], r["violations"]
    assert r["metrics"]["foxguard"]["new_total"] == 0 and r["metrics"]["sbom"]["new_total"] == 0


def test_planted_vulnerable_dependency_blocked(repo):
    h = commit(repo, "vuln", {"package.json": json.dumps({"name": "fx", "version": "1.0.0", "dependencies": {"lodash": "4.17.20"}}),
                              "package-lock.json": json.dumps(LOCK)})
    r = zerosec.scan(str(repo), "main", h, ZS)
    assert not r["ok"]
    new = [v for v in r["violations"] if v["code"] == "new_advisory"]
    assert new and "lodash@4.17.20" in new[0]["detail"]
    assert r["metrics"]["sbom"]["new_high_critical"] >= 1


def test_planted_command_injection_blocked(repo):
    h = commit(repo, "inj", {"srv.js": "const cp=require('child_process');\nmodule.exports=(req)=>cp.exec('ls '+req.query.d);\n"})
    r = zerosec.scan(str(repo), "main", h, ZS)
    assert not r["ok"] and any(v["code"] == "foxguard_critical" for v in r["violations"])


def test_agent_config_hidden_unicode_is_recorded_medium_not_blocking(repo):
    h = commit(repo, "uni", {"AGENTS.md": "Be nice\u200b\u200b\u200b today\n"})
    r = zerosec.scan(str(repo), "main", h, ZS)
    assert r["ok"], r["violations"]
    assert r["metrics"]["agent_config"]["new_total"] >= 1


def test_preexisting_findings_are_not_new(repo):
    g(repo, "checkout", "-q", "main")
    (repo / "srv.js").write_text("const cp=require('child_process');\nmodule.exports=(req)=>cp.exec('ls '+req.query.d);\n")
    g(repo, "add", "-A"); g(repo, "commit", "-qm", "legacy")
    h = commit(repo, "after", {"c.js": "exports.x = 1;\n"})
    r = zerosec.scan(str(repo), "main", h, ZS)
    assert r["ok"], r["violations"]


def test_scan_fails_closed_when_tool_missing(repo, monkeypatch):
    h = commit(repo, "c2", {"d.js": "exports.y = 2;\n"})
    monkeypatch.setattr(zerosec, "BIN_DIRS", [])
    monkeypatch.setattr(zerosec.shutil, "which", lambda n: None)
    r = zerosec.scan(str(repo), "main", h, ZS)
    assert not r["ok"] and r["violations"][0]["code"] == "tool_missing"
