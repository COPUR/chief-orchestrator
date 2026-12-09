"""Unit tests for orchestrator.shiftleft (shift-left CVE gate, Ali 9 Dec 2026 08:08). Written BEFORE the code.
shiftleft is stdlib-only so it can be vendored into every repo as scripts/security/shiftleft.py."""
import json, os, pathlib, subprocess, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import shiftleft as S

OSV = json.dumps({"results": [{"source": {"path": "/x/requirements.txt", "type": "lockfile"}, "packages": [
    {"package": {"name": "pyyaml", "version": "5.3.0", "ecosystem": "PyPI"},
     "groups": [{"ids": ["PYSEC-2020-96", "GHSA-6757-jp84-gxfx"], "max_severity": "9.8"},
                {"ids": ["GHSA-zzzz"], "max_severity": ""}],
     "vulnerabilities": [{"id": "GHSA-6757-jp84-gxfx", "database_specific": {"severity": "CRITICAL"}},
                         {"id": "GHSA-zzzz", "database_specific": {"severity": "MODERATE"}}]},
    {"package": {"name": "lodash", "version": "4.17.20", "ecosystem": "npm"},
     "groups": [{"ids": ["GHSA-35jh-r3h4-6jhm"], "max_severity": "7.2"}], "vulnerabilities": []}]}]})


def cfg(**over):
    env = {k: v for k, v in S.DEFAULTS.items()}
    env.update(over)
    return S.load_config(env)


# ---------- single config loader (defaults + validation in ONE place) ----------
def test_load_config_defaults():
    c = S.load_config({})
    assert c["dep_block"] == ("CRITICAL", "HIGH") and c["image_block"] == ("CRITICAL",) and c["k8s_block"] == ("CRITICAL",)
    assert c["timeout"] == 60 and c["baseline"] == ".security/cve-baseline.json"
    assert c["osv_db"].startswith(str(pathlib.Path.home())) and c["images"] == [] and c["k8s_paths"] == []
    assert c["bins"]["osv"] == "osv-scanner" and c["k8s_scanners"] == ("misconfig",)


def test_load_config_parses_images_paths_and_overrides():
    c = S.load_config({"SHIFT_LEFT_IMAGES": "api=nodejs:nodejs/Dockerfile;mock=.:Dockerfile.mock", "SHIFT_LEFT_K8S_PATHS": "k8s, deploy/k8s",
                       "SHIFT_LEFT_DEP_BLOCK": "critical", "SHIFT_LEFT_K8S_SCANNERS": "misconfig,vuln", "SHIFT_LEFT_TIMEOUT": "30"})
    assert c["images"] == [{"name": "api", "context": "nodejs", "dockerfile": "nodejs/Dockerfile"},
                           {"name": "mock", "context": ".", "dockerfile": "Dockerfile.mock"}]
    assert c["k8s_paths"] == ["k8s", "deploy/k8s"] and c["dep_block"] == ("CRITICAL",) and c["timeout"] == 30
    assert c["k8s_scanners"] == ("misconfig", "vuln")


@pytest.mark.parametrize("key,val", [("SHIFT_LEFT_DEP_BLOCK", "SEVERE"), ("SHIFT_LEFT_DEP_BLOCK", ""), ("SHIFT_LEFT_TIMEOUT", "abc"),
                                     ("SHIFT_LEFT_TIMEOUT", "0"), ("SHIFT_LEFT_IMAGES", "nameonly"), ("SHIFT_LEFT_IMAGES", "a=ctx"),
                                     ("SHIFT_LEFT_K8S_SCANNERS", "secret")])
def test_load_config_rejects_invalid(key, val):
    with pytest.raises(S.ConfigError):
        S.load_config({key: val})


# ---------- severities and OSV parsing ----------
@pytest.mark.parametrize("score,sev", [("9.8", "CRITICAL"), ("9.0", "CRITICAL"), ("7.2", "HIGH"), ("5", "MEDIUM"), ("0.1", "LOW"),
                                       ("0", "UNKNOWN"), ("", "UNKNOWN"), (None, "UNKNOWN"), ("CVSS:3.1/AV:N", "UNKNOWN")])
def test_severity_from_score(score, sev):
    assert S.severity_from_score(score) == sev


def test_parse_osv_groups_keys_and_severity_fallback():
    f = S.parse_osv(OSV)
    assert [(x["package"], x["severity"]) for x in f] == [("pyyaml", "CRITICAL"), ("pyyaml", "MEDIUM"), ("lodash", "HIGH")]
    assert f[0]["key"] == "osv:PyPI/pyyaml@5.3.0|GHSA-6757-jp84-gxfx" and f[0]["ids"] == ["GHSA-6757-jp84-gxfx", "PYSEC-2020-96"]
    assert f[0]["source"] == "requirements.txt"


def test_parse_osv_empty_and_invalid():
    assert S.parse_osv("") == [] and S.parse_osv('{"results": []}') == []
    with pytest.raises(ValueError):
        S.parse_osv("not json")


def test_evaluate_new_vs_baseline():
    f = S.parse_osv(OSV)
    ev = S.evaluate(f, ("CRITICAL", "HIGH"), {"osv:npm/lodash@4.17.20|GHSA-35jh-r3h4-6jhm"})
    assert ev["verdict"] == "block" and [x["package"] for x in ev["blocking"]] == ["pyyaml"]
    assert [x["package"] for x in ev["known"]] == ["lodash"] and [x["severity"] for x in ev["recorded"]] == ["MEDIUM"]
    ev2 = S.evaluate(f, ("CRITICAL", "HIGH"), {x["key"] for x in f})
    assert ev2["verdict"] == "pass" and len(ev2["known"]) == 3


def test_baseline_roundtrip(tmp_path):
    p = tmp_path / ".security/cve-baseline.json"
    assert S.load_baseline(p) == set()
    n = S.write_baseline(p, S.parse_osv(OSV) + [{"key": "unpinned:Dockerfile:node:20", "severity": "POLICY"}], "first baseline")
    d = json.loads(p.read_text())
    assert n == 4 and d["version"] == 1 and d["note"] == "first baseline" and d["counts"]["CRITICAL"] == 1 and d["counts"]["HIGH"] == 1
    assert S.load_baseline(p) == {e["key"] for e in d["entries"]}
    S.write_baseline(p, [{"key": "osv:x|1", "severity": "LOW"}], "merge keeps old")
    assert "osv:x|1" in S.load_baseline(p) and len(S.load_baseline(p)) == 5


# ---------- lockfiles and the osv runner ----------
def test_find_lockfiles_skips_vendor_dirs(tmp_path):
    for p in ["package-lock.json", "a/requirements.txt", "node_modules/x/package-lock.json", "b/go.mod", "build/pom.xml", ".git/x/yarn.lock", "c/README.md"]:
        (tmp_path / p).parent.mkdir(parents=True, exist_ok=True); (tmp_path / p).write_text("x")
    assert S.find_lockfiles(tmp_path) == ["a/requirements.txt", "b/go.mod", "package-lock.json"]


class Fake:
    def __init__(self, *results):
        self.results, self.calls = list(results), []

    def __call__(self, cmd, env=None, cwd=None, timeout=None, input=None):
        self.calls.append({"cmd": cmd, "env": env, "cwd": cwd, "input": input})
        r = self.results.pop(0) if self.results else (0, "", "")
        return r(cmd) if callable(r) else r


def test_osv_scan_command_and_codes(tmp_path):
    c = cfg()
    assert S.osv_scan(tmp_path, [], c, Fake()) == []
    run = Fake((1, OSV, ""))
    assert len(S.osv_scan(tmp_path, ["requirements.txt"], c, run)) == 3
    cmd = run.calls[0]["cmd"]
    assert cmd[:3] == ["osv-scanner", "scan", "source"] and "--offline-vulnerabilities" in cmd and cmd[-2:] == ["-L", "requirements.txt"]
    assert run.calls[0]["env"]["OSV_SCANNER_LOCAL_DB_CACHE_DIRECTORY"] == c["osv_db"]
    assert S.osv_scan(tmp_path, ["x"], c, Fake((128, "", "no packages"))) == []
    with pytest.raises(S.ScanError):
        S.osv_scan(tmp_path, ["x"], c, Fake((127, "", "boom token=abcdefghijkl")))


@pytest.mark.parametrize("eco,name,ver,fname,needle", [
    ("npm", "lodash", "4.17.20", "package-lock.json", '"node_modules/lodash"'),
    ("PyPI", "pyyaml", "5.3", "requirements.txt", "pyyaml==5.3"),
    ("pip", "pyyaml", "5.3", "requirements.txt", "pyyaml==5.3"),
    ("Go", "golang.org/x/net", "0.1.0", "go.mod", "require golang.org/x/net v0.1.0"),
    ("go", "golang.org/x/net", "v0.1.0", "go.mod", "require golang.org/x/net v0.1.0"),
    ("Maven", "org.apache.logging.log4j:log4j-core", "2.14.1", "gradle.lockfile", "org.apache.logging.log4j:log4j-core:2.14.1="),
    ("cargo", "time", "0.1.0", "Cargo.lock", 'name = "time"')])
def test_lockfile_for(eco, name, ver, fname, needle):
    f, body = S.lockfile_for(eco, name, ver)
    assert f == fname and needle in body


@pytest.mark.parametrize("eco,name,ver", [("cobol", "x", "1"), ("maven", "nogroup", "1"), ("npm", "", "1"), ("npm", "x", "")])
def test_lockfile_for_rejects(eco, name, ver):
    with pytest.raises(ValueError):
        S.lockfile_for(eco, name, ver)


def test_precheck_blocks_and_allows():
    r = S.precheck("PyPI", "pyyaml", "5.3", cfg(), Fake((1, OSV, "")))
    assert r["verdict"] == "block" and r["package"] == "PyPI:pyyaml@5.3" and len(r["blocking"]) == 2
    assert S.precheck("PyPI", "pyyaml", "6.0.2", cfg(), Fake((0, '{"results": []}', "")))["verdict"] == "pass"


# ---------- secrets and the pre-push hook ----------
Z = "0" * 40


def test_parse_prepush():
    txt = (f"refs/heads/a {'a'*40} refs/heads/a {'b'*40}\nrefs/heads/new {'c'*40} refs/heads/new {Z}\n"
           f"(delete) {Z} refs/heads/old {'d'*40}\n\n")
    assert S.parse_prepush(txt) == [f"{'b'*40}..{'a'*40}", f"{'c'*40} --not --remotes"]


def test_gitleaks_range_codes(tmp_path):
    c = cfg()
    run = Fake((0, "", ""))
    assert S.gitleaks_range(tmp_path, "a..b", c, run) == {"leaks": 0, "rules": []}
    cmd = run.calls[0]["cmd"]
    assert cmd[:2] == ["gitleaks", "git"] and "--redact" in cmd and cmd[cmd.index("--log-opts") + 1] == "a..b"

    def leaks(cmd):
        pathlib.Path(cmd[cmd.index("--report-path") + 1]).write_text(json.dumps([{"RuleID": "aws-access-token", "File": "a.env"}]))
        return (2, "", "")
    assert S.gitleaks_range(tmp_path, "a..b", c, Fake(leaks)) == {"leaks": 1, "rules": ["aws-access-token@a.env"]}
    with pytest.raises(S.ScanError):
        S.gitleaks_range(tmp_path, "a..b", c, Fake((1, "", "fatal")))


def test_prepush_verdicts(tmp_path):
    (tmp_path / "requirements.txt").write_text("pyyaml==5.3\n")
    stdin = f"refs/heads/a {'a'*40} refs/heads/a {'b'*40}\n"
    c = cfg()
    r = S.prepush(tmp_path, stdin, c, Fake((0, "", ""), (1, OSV, "")))
    assert r["verdict"] == "block" and r["secrets"] == 0 and "new HIGH/CRITICAL dependency advisories: 2" in r["reasons"]
    S.write_baseline(tmp_path / c["baseline"], S.parse_osv(OSV), "known")
    assert S.prepush(tmp_path, stdin, c, Fake((0, "", ""), (1, OSV, "")))["verdict"] == "pass"

    def leaks(cmd):
        pathlib.Path(cmd[cmd.index("--report-path") + 1]).write_text(json.dumps([{"RuleID": "generic-api-key", "File": "x"}]))
        return (2, "", "")
    r = S.prepush(tmp_path, stdin, c, Fake(leaks, (1, OSV, "")))
    assert r["verdict"] == "block" and r["secrets"] == 1 and r["reasons"][0].startswith("secrets in outgoing commits: 1")
    assert S.prepush(tmp_path, "", c, Fake((1, OSV, "")))["verdict"] == "pass"   # nothing outgoing: deps only (baselined)


# ---------- base images ----------
DF = """ARG NODE=node:20-alpine@sha256:abc
FROM --platform=linux/amd64 ${NODE} AS deps
FROM deps AS build
FROM ubuntu:22.04
FROM gcr.io/distroless/nodejs20-debian12
from scratch
FROM python:3.12-slim@sha256:def as run
"""


def test_dockerfile_bases():
    b = S.dockerfile_bases(DF)
    assert [(x["image"], x["pinned"], x["minimal"]) for x in b] == [
        ("node:20-alpine@sha256:abc", True, True), ("ubuntu:22.04", False, False),
        ("gcr.io/distroless/nodejs20-debian12", False, True), ("scratch", True, True), ("python:3.12-slim@sha256:def", True, True)]


def test_check_images_new_vs_baseline(tmp_path):
    (tmp_path / "svc").mkdir(); (tmp_path / "svc/Dockerfile").write_text(DF)
    (tmp_path / "node_modules").mkdir(); (tmp_path / "node_modules/Dockerfile").write_text("FROM x\n")
    r = S.check_images(tmp_path, set())
    assert r["verdict"] == "block" and r["unpinned_new"] == ["unpinned:svc/Dockerfile:ubuntu:22.04", "unpinned:svc/Dockerfile:gcr.io/distroless/nodejs20-debian12"]
    assert r["non_minimal"] == ["svc/Dockerfile:ubuntu:22.04"] and r["dockerfiles"] == ["svc/Dockerfile"]
    r2 = S.check_images(tmp_path, set(r["unpinned_new"]))
    assert r2["verdict"] == "pass" and len(r2["unpinned_known"]) == 2


# ---------- trivy parsing (image and k8s report shapes) ----------
TRIVY_IMG = json.dumps({"Results": [{"Target": "img (debian)", "Vulnerabilities": [
    {"VulnerabilityID": "CVE-1", "PkgName": "openssl", "InstalledVersion": "3.0.1", "Severity": "CRITICAL"},
    {"VulnerabilityID": "CVE-2", "PkgName": "zlib", "InstalledVersion": "1.2", "Severity": "HIGH"}]},
    {"Target": "app", "Vulnerabilities": None}]})
TRIVY_K8S = json.dumps({"ClusterName": "kind-x", "Resources": [{"Namespace": "default", "Kind": "Deployment", "Name": "api", "Results": [
    {"Target": "Deployment/api", "Misconfigurations": [{"ID": "KSV-0001", "Severity": "CRITICAL", "Status": "FAIL"},
                                                      {"ID": "KSV-0002", "Severity": "HIGH", "Status": "PASS"}],
     "Vulnerabilities": [{"VulnerabilityID": "CVE-3", "PkgName": "glibc", "InstalledVersion": "2", "Severity": "MEDIUM"}]}]}]})


def test_parse_trivy_image_and_k8s():
    i = S.parse_trivy(TRIVY_IMG)
    assert [(x["key"], x["severity"]) for x in i] == [("trivy:openssl@3.0.1|CVE-1", "CRITICAL"), ("trivy:zlib@1.2|CVE-2", "HIGH")]
    k = S.parse_trivy(TRIVY_K8S)
    assert [(x["key"], x["severity"]) for x in k] == [("misconfig:default/Deployment/api|KSV-0001", "CRITICAL"), ("trivy:glibc@2|CVE-3", "MEDIUM")]
    assert S.parse_trivy("") == []
    with pytest.raises(ValueError):
        S.parse_trivy("[1]")


# ---------- image build + trivy image + SBOM ----------
def test_image_scan_builds_scans_and_writes_sboms(tmp_path):
    c = cfg(SHIFT_LEFT_IMAGES="api=.:Dockerfile")
    out = tmp_path / "sbom"
    run = Fake((0, "", ""), (0, TRIVY_IMG, ""), (0, "{}", ""))
    r = S.image_scan(tmp_path, c, set(), out, run)
    assert r["verdict"] == "block" and r["images"][0]["critical"] == 1 and r["images"][0]["high"] == 1
    assert run.calls[0]["cmd"][:2] == ["docker", "build"] and run.calls[1]["cmd"][:2] == ["trivy", "image"]
    assert "cyclonedx" in run.calls[2]["cmd"] and r["sboms"] == [str(out / "api.cdx.json")]
    r = S.image_scan(tmp_path, c, {"trivy:openssl@3.0.1|CVE-1"}, out, Fake((0, "", ""), (0, TRIVY_IMG, ""), (0, "{}", "")))
    assert r["verdict"] == "pass"                       # HIGH is recorded only for images; the known critical is baselined
    assert S.image_scan(tmp_path, cfg(), set(), out, Fake())["verdict"] == "skipped"
    with pytest.raises(S.ScanError):
        S.image_scan(tmp_path, c, set(), out, Fake((1, "", "build failed")))
    with pytest.raises(S.ScanError):
        S.image_scan(tmp_path, c, set(), out, Fake((0, "", ""), (2, "", "trivy failed")))


# ---------- 0security diff in CI (foxguard: critical blocks, high recorded; agent-config: high/critical block) ----------
FOX = json.dumps({"findings": [{"rule_id": "js/no-eval", "severity": "critical", "file": "./a.js", "line": 3},
                               {"rule_id": "js/xss", "severity": "high", "file": "b.js", "line": 1}]})
AC = json.dumps({"findings": [{"ruleId": "agent-config/secret", "severity": "high", "file": ".mcp.json", "line": 2}]})


def test_zerosec_diff():
    c = cfg()
    r = S.zerosec_diff(".", "origin/main", c, set(), Fake((1, FOX, ""), (1, AC, "")), out_dir=None)
    assert r["verdict"] == "block" and [x["key"] for x in r["blocking"]] == ["foxguard:js/no-eval@a.js", "agent-config:agent-config/secret@.mcp.json"]
    assert [x["key"] for x in r["recorded"]] == ["foxguard:js/xss@b.js"]
    r = S.zerosec_diff(".", "origin/main", c, {"foxguard:js/no-eval@a.js", "agent-config:agent-config/secret@.mcp.json"},
                       Fake((0, FOX, ""), (0, AC, "")), out_dir=None)
    assert r["verdict"] == "pass"
    with pytest.raises(S.ScanError):
        S.zerosec_diff(".", "origin/main", c, set(), Fake((3, "", "x")), out_dir=None)
    with pytest.raises(S.ScanError):
        S.zerosec_diff(".", "origin/main", c, set(), Fake((0, FOX, ""), (5, "", "x")), out_dir=None)


# ---------- k8s inputs + ephemeral kind gate ----------
def _k8s_repo(tmp_path):
    (tmp_path / "k8s").mkdir(parents=True)
    (tmp_path / "k8s/api.yaml").write_text("apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: api\n")
    (tmp_path / "k8s/values.yaml").write_text("replicas: 1\n")
    (tmp_path / "chart/templates").mkdir(parents=True)
    (tmp_path / "chart/Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 0.1.0\n")
    (tmp_path / "chart/templates/d.yaml").write_text("apiVersion: v1\nkind: Service\nmetadata:\n  name: {{ .Release.Name }}\n")
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (tmp_path / ".github/workflows/ci.yml").write_text("apiVersion: x\nkind: Deployment\n")
    (tmp_path / "docker-compose.yml").write_text("services: {}\n")
    return tmp_path


def test_k8s_inputs(tmp_path):
    r = S.k8s_inputs(_k8s_repo(tmp_path), cfg())
    assert r == {"manifests": ["k8s/api.yaml"], "charts": ["chart"], "compose": ["docker-compose.yml"]}
    assert S.k8s_inputs(tmp_path, cfg(SHIFT_LEFT_K8S_PATHS="chart"))["manifests"] == []


def test_kind_gate_skips_defers_runs_and_always_tears_down(tmp_path):
    empty = tmp_path / "empty"; empty.mkdir()
    assert S.kind_gate(empty, cfg(), Fake(), lambda: {"ok": True})["state"] == "skipped"
    repo = _k8s_repo(tmp_path / "r")
    assert S.kind_gate(repo, cfg(), Fake(), lambda: {"ok": False, "reason": "swap"})["state"] == "deferred"

    def by_cmd(cmd):
        if cmd[0] == "trivy":   # the empty-cluster (platform) scan sees kind's own objects only; the repo adds KSV-0001
            out = cmd[cmd.index("--output") + 1]
            pathlib.Path(out).write_text('{"Resources": []}' if "platform" in out else TRIVY_K8S)
        return (0, "", "")
    run = Fake(*([by_cmd] * 12))
    r = S.kind_gate(repo, cfg(SHIFT_LEFT_KOMPOSE_BIN="/nonexistent/kompose"), run, lambda: {"ok": True})
    kc = run.calls[0]["cmd"][run.calls[0]["cmd"].index("--kubeconfig") + 1]
    assert all("--kubeconfig" in c["cmd"] and kc in c["cmd"] for c in run.calls if c["cmd"][0] in ("kubectl", "trivy"))
    tools = [c["cmd"][0] for c in run.calls]
    assert r["state"] == "block" and r["applied"] == 2 and r["compose"] == "skipped: kompose not installed"
    assert tools[0] == "kind" and run.calls[0]["cmd"][1:3] == ["create", "cluster"] and run.calls[-1]["cmd"][1:3] == ["delete", "cluster"]
    assert "trivy" in tools and "helm" in tools
    run = Fake(*([by_cmd] * 12))
    r = S.kind_gate(repo, cfg(), run, lambda: {"ok": True}, baseline={"misconfig:default/Deployment/api|KSV-0001"})
    assert r["state"] == "pass"
    run = Fake((1, "", "no docker"))
    r = S.kind_gate(repo, cfg(), run, lambda: {"ok": True})
    assert r["state"] == "error" and run.calls[-1]["cmd"][1:3] == ["delete", "cluster"]


# ---------- CLI ----------
def test_cli(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(S, "_default_guard", lambda c: {"ok": True})
    (tmp_path / "requirements.txt").write_text("pyyaml==5.3\n")
    assert S.main(["config"], env={}) == 0 and '"dep_block"' in capsys.readouterr().out
    assert S.main(["config"], env={"SHIFT_LEFT_TIMEOUT": "x"}) == 2
    assert S.main(["precheck", "PyPI", "pyyaml", "5.3"], run=Fake((1, OSV, "")), env={}) == 1
    assert S.main(["precheck", "cobol", "x", "1"], run=Fake(), env={}) == 2
    assert S.main(["lockscan", str(tmp_path)], run=Fake((1, OSV, "")), env={}) == 1
    assert S.main(["baseline", str(tmp_path), "--note", "t"], run=Fake((1, OSV, "")), env={}) == 0
    assert S.main(["lockscan", str(tmp_path)], run=Fake((1, OSV, "")), env={}) == 0
    assert S.main(["secrets", str(tmp_path), "a..b"], run=Fake((0, "", "")), env={}) == 0
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(""))
    assert S.main(["prepush", str(tmp_path)], run=Fake((1, OSV, "")), env={}) == 0
    assert S.main(["images", str(tmp_path)], run=Fake(), env={}) == 0
    tf = tmp_path / "t.json"; tf.write_text(TRIVY_IMG)
    assert S.main(["trivy-eval", str(tf), "--kind", "image", "--root", str(tmp_path)], env={}) == 1
    assert S.main(["baseline", str(tmp_path), "--note", "t", "--trivy", str(tf)], run=Fake((1, OSV, "")), env={}) == 0
    assert S.main(["trivy-eval", str(tf), "--kind", "image", "--root", str(tmp_path)], env={}) == 0
    assert S.main(["image-scan", str(tmp_path), "--out", str(tmp_path / "sb")], run=Fake(), env={}) == 0
    assert S.main(["zerosec", str(tmp_path), "origin/main"], run=Fake((0, '{"findings": []}', ""), (0, '{"findings": []}', "")), env={}) == 0
    assert S.main(["kind-gate", str(tmp_path)], run=Fake(), env={}) == 0
    assert S.main(["lockscan", str(tmp_path)], run=Fake((127, "", "x")), env={}) == 2
    with pytest.raises(SystemExit):
        S.main(["nope"], env={})


def test_default_runner_and_guard(tmp_path):
    # same contract (stdin echoed, stderr captured, exit code returned) without a shell interpreter, which the runner now rejects
    rc, out, err = S._default_run([sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read()); sys.stderr.write('e\\n'); sys.exit(3)"],
                                  input="hi")
    assert (rc, out, err.strip()) == (3, "hi", "e")
    g = tmp_path / "g.sh"; g.write_text('#!/bin/sh\necho \'{"ok":false,"reason":"t"}\'\n'); g.chmod(0o755)
    assert S._default_guard(cfg(SHIFT_LEFT_MAC_GUARD=str(g))) == {"ok": False, "reason": "t"}
    assert S._default_guard(cfg(SHIFT_LEFT_MAC_GUARD=str(tmp_path / "missing")))["ok"] is True   # CI runners have no mac_guard


def test_image_scan_runs_prebuild_first_and_fails_closed(tmp_path):
    c = cfg(SHIFT_LEFT_IMAGES="api=.:Dockerfile", SHIFT_LEFT_PREBUILD="./gradlew --no-daemon :svc:bootJar")
    assert c["prebuild"] == "./gradlew --no-daemon :svc:bootJar" and cfg()["prebuild"] == ""
    run = Fake((0, "", ""), (0, "", ""), (0, '{"Results": []}', ""), (0, "{}", ""))
    r = S.image_scan(tmp_path, c, set(), tmp_path / "sb", run)
    # no shell: the configured command is split into argv (foxguard py/no-command-injection hardening, 9 Dec 2026)
    assert run.calls[0]["cmd"] == ["./gradlew", "--no-daemon", ":svc:bootJar"] and run.calls[0]["cwd"] == str(tmp_path)
    assert r["verdict"] == "pass" and r["prebuild"] == "ok"
    with pytest.raises(S.ScanError):
        S.image_scan(tmp_path, c, set(), tmp_path / "sb", Fake((1, "", "gradle failed")))


def test_osv_scan_skips_network_resolution_unless_configured(tmp_path):
    run = Fake((0, '{"results": []}', ""), (0, '{"results": []}', ""))
    S.osv_scan(tmp_path, ["pom.xml"], cfg(), run)
    S.osv_scan(tmp_path, ["pom.xml"], cfg(SHIFT_LEFT_OSV_RESOLVE="true"), run)
    assert "--no-resolve" in run.calls[0]["cmd"] and "--no-resolve" not in run.calls[1]["cmd"]
    with pytest.raises(S.ConfigError):
        cfg(SHIFT_LEFT_OSV_RESOLVE="maybe")


def test_image_scan_removes_the_built_image_afterwards(tmp_path):
    run = Fake((0, "", ""), (0, '{"Results": []}', ""), (0, "{}", ""), (0, "", ""))
    S.image_scan(tmp_path, cfg(SHIFT_LEFT_IMAGES="api=.:Dockerfile"), set(), tmp_path / "sb", run)
    assert run.calls[-1]["cmd"] == ["docker", "image", "rm", "-f", "shift-left-scan/api:local"]


def test_default_runner_refuses_anything_but_an_argv_list():
    for bad in ("echo hi", ["echo", 1], [], None):
        with pytest.raises(TypeError):
            S._default_run(bad)


def test_kind_gate_applies_namespaces_first_records_errors_and_ignores_platform_findings(tmp_path):
    (tmp_path / "k").mkdir()
    (tmp_path / "k/a-deploy.yaml").write_text("apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: d\n  namespace: ns\n")
    (tmp_path / "k/z-ns.yaml").write_text("apiVersion: v1\nkind: Namespace\nmetadata:\n  name: ns\n")

    def by_cmd(cmd):
        if cmd[0] == "trivy":
            pathlib.Path(cmd[cmd.index("--output") + 1]).write_text(TRIVY_K8S)   # same findings before and after: platform only
        if cmd[0] == "kubectl" and cmd[-1].endswith("a-deploy.yaml"):
            return (1, "", "error: no matches for kind token=abcdefghijklmnop")
        return (0, "", "")
    run = Fake(*([by_cmd] * 12))
    r = S.kind_gate(tmp_path, cfg(), run, lambda: {"ok": True}, baseline=set())
    applies = [c["cmd"][-1] for c in run.calls if c["cmd"][0] == "kubectl"]
    assert applies[0].endswith("z-ns.yaml") and r["applied"] == 1 and r["apply_failed"][0]["file"] == "k/a-deploy.yaml"
    assert "abcdefghijklmnop" not in r["apply_failed"][0]["error"]
    assert r["state"] == "incomplete" and r["platform_findings"] == 2 and r["new_blocking"] == []


def test_verdict_code_maps_error_and_incomplete_to_2_never_to_pass():
    assert [S._verdict_code(v) for v in ("pass", "skipped", "deferred", "block", "error", "incomplete")] == [0, 0, 0, 1, 2, 2]


# ---------- pre-push: only advisories the push INTRODUCES block (real git, fake osv) ----------
def _git(repo, *a):
    import subprocess
    return subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                               "GIT_COMMITTER_EMAIL": "t@x"}).stdout.strip()


def _osv_by_content(cmd, env=None, cwd=None, timeout=None, input=None):
    """Fake osv-scanner: pyyaml 5.3 => the OSV fixture's advisories; anything else => clean."""
    body = "".join(pathlib.Path(cwd, cmd[i + 1]).read_text() for i, t in enumerate(cmd) if t == "-L")
    return (1, OSV, "") if "pyyaml==5.3" in body else (0, json.dumps({"results": []}), "")


def _gitleaks_clean(cmd, **k):
    if cmd[0] == "gitleaks":
        pathlib.Path(cmd[cmd.index("--report-path") + 1]).write_text("[]")
        return (0, "", "")
    return _osv_by_content(cmd, **k)


def test_prepush_blocks_only_what_the_push_introduces(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "requirements.txt").write_text("pyyaml==6.0\n")
    _git(tmp_path, "add", "."); _git(tmp_path, "commit", "-qm", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "requirements.txt").write_text("pyyaml==5.3\n")
    (tmp_path / "README").write_text("x")
    _git(tmp_path, "add", "."); _git(tmp_path, "commit", "-qm", "downgrade")
    head = _git(tmp_path, "rev-parse", "HEAD")
    c = cfg()
    r = S.prepush(tmp_path, f"refs/heads/main {head} refs/heads/main {base}\n", c, _gitleaks_clean)
    assert r["dep_mode"] == "introduced-by-push" and r["verdict"] == "block" and len(r["deps"]["blocking"]) == 2
    # a push that does not touch lockfiles never blocks on existing debt
    (tmp_path / "README").write_text("y"); _git(tmp_path, "commit", "-qam", "docs")
    head2 = _git(tmp_path, "rev-parse", "HEAD")
    r = S.prepush(tmp_path, f"refs/heads/main {head2} refs/heads/main {head}\n", c, _gitleaks_clean)
    assert r["dep_mode"] == "introduced-by-push" and r["verdict"] == "pass"
    # new branch (remote sha zero) with no origin refs: cannot diff -> worktree vs baseline
    r = S.prepush(tmp_path, f"refs/heads/n {head2} refs/heads/n {'0'*40}\n", c, _gitleaks_clean)
    assert r["dep_mode"] == "worktree-vs-baseline" and r["verdict"] == "block"


def test_push_base_uses_merge_base_with_origin_and_lockfile_absent_at_base(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "README").write_text("x"); _git(tmp_path, "add", "."); _git(tmp_path, "commit", "-qm", "a")
    a = _git(tmp_path, "rev-parse", "HEAD")
    _git(tmp_path, "update-ref", "refs/remotes/origin/main", a)
    (tmp_path / "requirements.txt").write_text("pyyaml==5.3\n"); _git(tmp_path, "add", "."); _git(tmp_path, "commit", "-qm", "b")
    b = _git(tmp_path, "rev-parse", "HEAD")
    assert S._push_base(tmp_path, None, b) == a
    assert S._push_base(tmp_path, "f" * 40, b) == a          # unknown remote sha -> merge-base
    found = S._introduced(tmp_path, [(None, b)], cfg(), _osv_by_content)
    assert len(found) == 3                                     # lockfile did not exist at base: all its advisories are new


def test_default_guard_unparsed_output(tmp_path, monkeypatch):
    g = tmp_path / "guard"; g.write_text("#!/bin/sh\necho not-json\nexit 1\n"); g.chmod(0o755)
    assert S._default_guard(cfg(SHIFT_LEFT_MAC_GUARD=str(g))) == {"ok": False, "reason": "unparsed"}


def test_kind_gate_trivy_error_helm_failure_and_compose(tmp_path, monkeypatch):
    (tmp_path / "chart").mkdir()
    (tmp_path / "chart/Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 0.1.0\n")
    (tmp_path / "docker-compose.yml").write_text("services: {a: {image: x}}\n")
    (tmp_path / "k").mkdir(); (tmp_path / "k/a.yaml").write_text("apiVersion: v1\nkind: ConfigMap\nmetadata: {name: a}\n")
    monkeypatch.setattr(S.shutil, "which", lambda b: "/usr/bin/" + b)

    def helm_fails(cmd):
        if cmd[0] == "helm":
            return (1, "", "Error: chart broken")
        if cmd[0] == "trivy":
            pathlib.Path(cmd[cmd.index("--output") + 1]).write_text('{"Resources": []}')
        return (0, "", "")
    run = Fake(*([helm_fails] * 12))
    r = S.kind_gate(tmp_path, cfg(), run, lambda: {"ok": True}, baseline=set())
    assert r["compose"] == "converted" and any(f["file"] == "chart" for f in r["apply_failed"]) and r["state"] == "incomplete"
    assert any(c["cmd"][0] == "kompose" for c in run.calls)

    run = Fake(*([lambda cmd: (3, "", "trivy boom") if cmd[0] == "trivy" else (0, "", "")] * 12))
    r = S.kind_gate(tmp_path, cfg(), run, lambda: {"ok": True}, baseline=set())
    assert r["state"] == "error" and "trivy k8s (platform) rc=3" in r["error"]
    assert run.calls[-1]["cmd"][:3] == ["kind", "delete", "cluster"]


# ---------- command-injection hardening (Ali, 9 Dec 2026 09:37: no reviewed exception; fix in code) ----------
SHELLS = ["sh", "bash", "/bin/bash", "/usr/bin/zsh", "dash", "ksh", "fish", "env", "/usr/bin/env", "xargs", "eval", "cmd.exe",
          "powershell", "pwsh", "python3 -c"]


@pytest.mark.parametrize("bad", [
    "echo hi",                                   # a shell string, not an argv list
    [],                                          # empty
    ["git", 5],                                  # non-str argument
    ["bash", "-c", "touch pwned"],                # shell interpreter
    ["/bin/sh", "-c", "id"],
    ["env", "X=1", "bash", "-c", "id"],
    ["git", "status\x00; rm -rf /"],              # NUL injection
    ["git\nstatus"],                             # newline in the program
    ["", "x"],                                   # empty program
])
def test_runner_rejects_malicious_or_shell_commands(bad, tmp_path, monkeypatch):
    marker = tmp_path / "pwned"
    monkeypatch.chdir(tmp_path)
    with pytest.raises((TypeError, ValueError)):
        S._default_run(bad)
    assert not marker.exists()


def test_runner_passes_shell_metacharacters_as_literal_arguments(tmp_path):
    payload = f"; touch {tmp_path}/pwned; $(touch {tmp_path}/pwned2) `touch {tmp_path}/pwned3` | touch {tmp_path}/pwned4"
    rc, out, _ = S._default_run(["/bin/echo", payload])
    assert rc == 0 and out.strip() == payload
    assert not any((tmp_path / n).exists() for n in ("pwned", "pwned2", "pwned3", "pwned4"))


def test_runner_keeps_subprocess_run_semantics(tmp_path):
    rc, out, err = S._default_run(["/bin/cat"], input="hello")
    assert (rc, out) == (0, "hello")
    rc, _, _ = S._default_run(["/usr/bin/false"])
    assert rc == 1
    with pytest.raises(subprocess.TimeoutExpired):
        S._default_run(["/bin/sleep", "5"], timeout=0.3)


@pytest.mark.parametrize("pre", ["bash -c 'touch pwned'", "sh -c id", "/bin/zsh -c id", "env FOO=1 ./gradlew", "xargs rm"])
def test_config_rejects_shell_prebuild(pre):
    with pytest.raises(S.ConfigError):
        cfg(SHIFT_LEFT_PREBUILD=pre)


def test_config_accepts_gradle_prebuild_argv():
    c = cfg(SHIFT_LEFT_PREBUILD="./gradlew --no-daemon -q :a:bootJar -x test")
    assert c["prebuild_argv"] == ["./gradlew", "--no-daemon", "-q", ":a:bootJar", "-x", "test"]


def test_foxguard_reports_no_command_injection_in_the_gate():
    fox = pathlib.Path.home() / "grok-handover/var/ext/bin/foxguard-darwin-arm64"
    assert fox.exists(), "foxguard is required for this regression test"
    import subprocess as sp
    src = pathlib.Path(__file__).resolve().parents[2] / "src/orchestrator/shiftleft.py"
    out = sp.run([str(fox), str(src), "-f", "json"], capture_output=True, text=True).stdout
    d = json.loads(out or "{}")
    fs = d if isinstance(d, list) else d.get("findings", [])
    assert [f for f in fs if f.get("rule_id") == "py/no-command-injection"] == []
