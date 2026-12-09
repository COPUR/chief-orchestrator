"""The Node port of the shift-left gate (templates/shift-left/shiftleft.mjs, vendored into DEN which bans Python) must give the
same JSON and exit codes as the Python gate. Differential tests on fixtures; no network."""
import json, os, pathlib, subprocess
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
MJS = ROOT / "templates/shift-left/shiftleft.mjs"
PY = ROOT / "src/orchestrator/shiftleft.py"


def both(args, cwd, stdin=None, env=None):
    e = {k: v for k, v in os.environ.items() if not k.startswith("SHIFT_LEFT_")}
    e.update(env or {})
    e["SHIFT_LEFT_MAC_GUARD"] = "/nonexistent"
    a = subprocess.run(["node", str(MJS), *args], cwd=cwd, input=stdin, capture_output=True, text=True, env=e)
    b = subprocess.run([str(ROOT / ".venv/bin/python"), str(PY), *args], cwd=cwd, input=stdin, capture_output=True, text=True, env=e)
    return a, b


def same(a, b, drop=("elapsed_s", "cluster")):
    ja, jb = json.loads(a.stdout), json.loads(b.stdout)
    for d in drop:
        ja.pop(d, None); jb.pop(d, None)
    assert a.returncode == b.returncode, (a.returncode, b.returncode, a.stderr[-300:], b.stderr[-300:])
    assert ja == jb


def test_config_parity(tmp_path):
    same(*both(["config"], tmp_path))
    same(*both(["config"], tmp_path, env={"SHIFT_LEFT_IMAGES": "api=nodejs:nodejs/Dockerfile", "SHIFT_LEFT_PREBUILD": "./gradlew bootJar"}))


def test_config_invalid_parity(tmp_path):
    a, b = both(["config"], tmp_path, env={"SHIFT_LEFT_DEP_BLOCK": "NOPE"})
    assert a.returncode == b.returncode == 2
    a, b = both(["config"], tmp_path, env={"SHIFT_LEFT_PREBUILD": "bash -c id"})
    assert a.returncode == b.returncode == 2


def repo(tmp_path):
    r = tmp_path / "r"; (r / ".security").mkdir(parents=True)
    (r / "Dockerfile").write_text("FROM node:20\nFROM gcr.io/distroless/nodejs20-debian12@sha256:abc\n")
    (r / "k8s").mkdir()
    (r / "k8s/deploy.yaml").write_text("apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: d\n")
    (r / "k8s/ns.yaml").write_text("apiVersion: v1\nkind: Namespace\nmetadata:\n  name: ns\n")
    (r / ".security/cve-baseline.json").write_text(json.dumps({"entries": [{"key": "unpinned:Dockerfile:node:20", "severity": "POLICY"}]}))
    return r


def test_images_parity(tmp_path):
    same(*both(["images", "."], repo(tmp_path)))


def test_kind_gate_skips_parity_when_no_manifests(tmp_path):
    r = tmp_path / "e"; r.mkdir()
    same(*both(["kind-gate", "."], r))


def test_dockerfile_and_trivy_parsing_parity():
    import sys
    sys.path.insert(0, str(ROOT / "src"))
    from orchestrator import shiftleft as P
    df = 'ARG NODE=node:20-alpine@sha256:abc\nFROM --platform=linux/amd64 ${NODE} AS deps\nFROM deps AS build\nFROM ubuntu:22.04\nfrom scratch\n'
    trivy = json.dumps({"Results": [{"Target": "t", "Vulnerabilities": [{"PkgName": "zlib", "InstalledVersion": "1.2", "VulnerabilityID": "CVE-1", "Severity": "CRITICAL"}],
                                     "Misconfigurations": [{"ID": "KSV-1", "Severity": "HIGH", "Status": "FAIL"}, {"ID": "KSV-2", "Severity": "LOW", "Status": "PASS"}]}],
                        "Resources": [{"Namespace": "n", "Kind": "ClusterRole", "Name": "admin", "Results": [{"Misconfigurations": [{"ID": "KSV-0041", "Severity": "CRITICAL"}]}]}]})
    js = ("import(process.argv[1]).then(m=>{const df=process.argv[2], t=process.argv[3];"
          "console.log(JSON.stringify({df:m.dockerfileBases(df), trivy:m.parseTrivy(t)}))})")
    out = subprocess.run(["node", "-e", js, str(MJS), df, trivy], capture_output=True, text=True, check=True).stdout
    got = json.loads(out)
    assert got["df"] == P.dockerfile_bases(df)
    assert got["trivy"] == P.parse_trivy(trivy)


def test_prepush_parity_on_real_tools(tmp_path):
    r = repo(tmp_path)
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    a, b = both(["prepush", "."], r, stdin="")
    same(a, b)
