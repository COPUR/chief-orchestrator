"""Functional tests with the REAL tools (osv-scanner offline DB, gitleaks, git hooks) on planted fixtures. Written BEFORE the code."""
import json, os, pathlib, subprocess, sys, time
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
import pytest
from orchestrator import shiftleft as S, rollout as R

ENV = {"SHIFT_LEFT_OSV_DB": str(pathlib.Path.home() / "grok-handover/var/osv-db")}


def g(r, *a, env=None):
    return subprocess.run(["git", *a], cwd=r, check=True, text=True, capture_output=True, env=env).stdout.strip()


def fake_aws_key():   # built at runtime so no literal secret ever sits in this repo
    return "".join(["AK", "IA", "Z7QW", "PL3X", "M6RT", "K2VB"])   # base32 like real AWS ids; join() is not constant-folded into .pyc


def test_tools_installed():
    for t in ("osv-scanner", "gitleaks", "trivy"):
        assert subprocess.run(["which", t], capture_output=True).returncode == 0, t


def test_precheck_real_blocks_critical_and_high_and_allows_fixed():
    c = S.load_config(ENV)
    r = S.precheck("PyPI", "pyyaml", "5.3", c)
    assert r["verdict"] == "block" and any(x["severity"] == "CRITICAL" for x in r["blocking"])
    assert S.precheck("npm", "lodash", "4.17.20", c)["verdict"] == "block"            # HIGH blocks for dependencies
    assert S.precheck("PyPI", "pyyaml", "6.0.2", c)["verdict"] == "pass"


def test_dep_precheck_bin_exit_codes():
    b = str(ROOT / "bin/dep-precheck")
    env = {**os.environ, **ENV}
    assert subprocess.run([b, "PyPI", "pyyaml", "5.3"], capture_output=True, env=env).returncode == 1
    assert subprocess.run([b, "PyPI", "pyyaml", "6.0.2"], capture_output=True, env=env).returncode == 0


@pytest.fixture()
def pushrepo(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    r = tmp_path / "work"; r.mkdir()
    g(r, "init", "-q", "-b", "main"); g(r, "config", "user.email", "t@x.invalid"); g(r, "config", "user.name", "t")
    g(r, "remote", "add", "origin", str(remote))
    (r / "requirements.txt").write_text("pyyaml==6.0.2\n"); (r / "app.py").write_text("print('ok')\n")
    g(r, "add", "-A"); g(r, "commit", "-qm", "base"); g(r, "push", "-q", "origin", "main")
    res = R.install_hook(r)
    assert res["installed"].endswith("hooks/pre-push")
    return r


def push(r):
    env = {**os.environ, **ENV}
    return subprocess.run(["git", "push", "origin", "HEAD:main"], cwd=r, text=True, capture_output=True, env=env)


def test_hook_blocks_secret_in_outgoing_commit(pushrepo):
    (pushrepo / "conf.py").write_text(f'AWS_ACCESS_KEY_ID = "{fake_aws_key()}"\n')
    g(pushrepo, "add", "-A"); g(pushrepo, "commit", "-qm", "leak")
    p = push(pushrepo)
    assert p.returncode != 0 and "secrets in outgoing commits" in p.stderr and fake_aws_key() not in p.stderr + p.stdout


def test_hook_blocks_new_critical_dependency_then_baseline_allows(pushrepo):
    (pushrepo / "requirements.txt").write_text("pyyaml==5.3\n")
    g(pushrepo, "add", "-A"); g(pushrepo, "commit", "-qm", "vuln dep")
    p = push(pushrepo)
    assert p.returncode != 0 and "new HIGH/CRITICAL dependency advisories" in p.stderr
    env = {**os.environ, **ENV}
    assert subprocess.run([sys.executable, str(ROOT / "src/orchestrator/shiftleft.py"), "baseline", str(pushrepo), "--note", "accepted by test"],
                          env=env, capture_output=True).returncode == 0
    g(pushrepo, "add", "-A"); g(pushrepo, "commit", "-qm", "baseline")
    assert push(pushrepo).returncode == 0


def test_hook_clean_push_is_fast(pushrepo):
    (pushrepo / "app.py").write_text("print('ok2')\n")
    g(pushrepo, "add", "-A"); g(pushrepo, "commit", "-qm", "clean")
    t = time.time(); p = push(pushrepo)
    assert p.returncode == 0, p.stderr
    assert time.time() - t < 60


def test_install_hook_chains_existing_hook_and_is_idempotent(tmp_path):
    r = tmp_path / "r"; r.mkdir(); g(r, "init", "-q")
    hooks = pathlib.Path(g(r, "rev-parse", "--absolute-git-dir")) / "hooks"
    (hooks / "pre-push").write_text("#!/bin/sh\necho old-hook\n"); (hooks / "pre-push").chmod(0o755)
    a = R.install_hook(r); b = R.install_hook(r)
    assert a["chained"] == "pre-push.local" and b["chained"] == "pre-push.local"
    assert "old-hook" in (hooks / "pre-push.local").read_text() and R.HOOK_MARK in (hooks / "pre-push").read_text()


def test_vendor_writes_identical_tool_init_script_and_workflow(tmp_path):
    r = tmp_path / "repo"; r.mkdir(); g(r, "init", "-q")
    files = R.vendor(r, private=False, default_branch="main", images="api=.:Dockerfile", k8s_paths="")
    assert sorted(files) == [".github/workflows/shift-left-cve.yml", "scripts/security/install-tools.sh",
                             "scripts/security/shift-left-init.sh", "scripts/security/shiftleft.py",
                             "scripts/security/tests/test_shiftleft_vendored.py"]
    assert (r / "scripts/security/shiftleft.py").read_bytes() == (ROOT / "src/orchestrator/shiftleft.py").read_bytes()
    init = (r / "scripts/security/shift-left-init.sh").read_text()
    assert 'SHIFT_LEFT_IMAGES:=api=.:Dockerfile' in init and "shiftleft.py\" config" in init
    out = subprocess.run(["bash", "-c", ". scripts/security/shift-left-init.sh && echo $SHIFT_LEFT_DEP_BLOCK"], cwd=r, text=True, capture_output=True)
    assert out.returncode == 0 and out.stdout.strip().endswith("CRITICAL,HIGH")
    bad = subprocess.run(["bash", "-c", "SHIFT_LEFT_TIMEOUT=x . scripts/security/shift-left-init.sh"], cwd=r, text=True, capture_output=True)
    assert bad.returncode != 0
    wf = (r / ".github/workflows/shift-left-cve.yml").read_text()
    assert "runs-on: ubuntu-latest" in wf and "__" not in wf


def test_hook_only_blocks_advisories_the_push_introduces(tmp_path):
    """Other workers' branches have no baseline file yet: a push that does not touch a lockfile must not be blocked by
    advisories that are already on the remote; a push that bumps a lockfile into a vulnerable version must be."""
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    r = tmp_path / "w"; r.mkdir()
    g(r, "init", "-q", "-b", "main"); g(r, "config", "user.email", "t@x.invalid"); g(r, "config", "user.name", "t")
    g(r, "remote", "add", "origin", str(remote))
    (r / "requirements.txt").write_text("pyyaml==5.3\n")             # known debt already on the remote, no baseline
    g(r, "add", "-A"); g(r, "commit", "-qm", "base"); g(r, "push", "-q", "origin", "main")
    R.install_hook(r)
    (r / "app.py").write_text("print(1)\n"); g(r, "add", "-A"); g(r, "commit", "-qm", "unrelated")
    assert push(r).returncode == 0
    g(r, "checkout", "-q", "-b", "feat/x")
    (r / "app.py").write_text("print(2)\n"); g(r, "add", "-A"); g(r, "commit", "-qm", "new branch, unrelated")
    env = {**os.environ, **ENV}
    assert subprocess.run(["git", "push", "origin", "feat/x"], cwd=r, capture_output=True, env=env).returncode == 0
    (r / "requirements.txt").write_text("pyyaml==5.3\nurllib3==1.26.4\n"); g(r, "add", "-A"); g(r, "commit", "-qm", "adds a vulnerable dep")
    p = subprocess.run(["git", "push", "origin", "feat/x"], cwd=r, text=True, capture_output=True, env=env)
    assert p.returncode != 0 and "urllib3" in p.stderr and "pyyaml" not in p.stderr


def test_hook_is_self_contained_when_repo_has_no_vendored_tool(tmp_path):
    r = tmp_path / "r"; r.mkdir(); g(r, "init", "-q")
    res = R.install_hook(r)
    hooks = pathlib.Path(res["installed"]).parent
    assert (hooks / "shift-left/shiftleft.py").read_bytes() == (ROOT / "src/orchestrator/shiftleft.py").read_bytes()
    assert str(ROOT) not in (hooks / "pre-push").read_text()


def test_vendored_contract_tests_pass_inside_a_vendored_repo(tmp_path):
    import subprocess
    r = tmp_path / "repo"; r.mkdir(); g(r, "init", "-q")
    R.vendor(r, private=True, default_branch="main", images="", k8s_paths="")
    (r / ".security").mkdir(); (r / ".security/cve-baseline.json").write_text('{"entries": []}')
    out = subprocess.run(["python3", "-m", "unittest", "discover", "-s", "scripts/security/tests"], cwd=r, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr[-600:]
    assert "Ran 7 tests" in out.stderr
