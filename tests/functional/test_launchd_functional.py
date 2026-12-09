"""Functional: bin/launchd.sh end to end against a fake launchctl and a throwaway LaunchAgents dir (the real ~/Library/LaunchAgents
is never touched), real plutil -lint on every generated plist, the real mac_guard contract and the real runtime import check.
Written BEFORE the wrapper (red first)."""
import json, os, pathlib, plistlib, subprocess, sys
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
import pytest, yaml
from orchestrator import config as C, launchd as L

FAKE_CTL = r'''#!/usr/bin/env bash
# state: $CTL_STATE/loaded (one label per line); every call is appended to $CTL_STATE/calls
echo "$*" >> "$CTL_STATE/calls"; touch "$CTL_STATE/loaded"
case "$1" in
  print) l="${2##*/}"; if grep -qx "$l" "$CTL_STATE/loaded"; then printf '%s = {\n\tstate = running\n\tpid = 777\n\tlast exit code = 0\n}\n' "$2"; else exit 113; fi;;
  bootstrap) basename "$3" .plist >> "$CTL_STATE/loaded";;
  bootout) l="${2##*/}"; grep -vx "$l" "$CTL_STATE/loaded" > "$CTL_STATE/l2" || true; mv "$CTL_STATE/l2" "$CTL_STATE/loaded";;
esac
'''


@pytest.fixture()
def env(tmp_path):
    rt = tmp_path / "rt"; rt.mkdir()
    (rt / ".venv").symlink_to(sys.prefix); (rt / "src").symlink_to(ROOT / "src"); (rt / "config").symlink_to(ROOT / "config")
    subprocess.run(["git", "init", "-q", str(rt)], check=True)
    (tmp_path / "state").mkdir(); (tmp_path / "ctl").mkdir()
    ctl = tmp_path / "launchctl"; ctl.write_text(FAKE_CTL); ctl.chmod(0o755)
    guard = tmp_path / "guard.sh"; guard.write_text('#!/bin/sh\necho \'{"ok":true,"reason":"stub"}\'\n'); guard.chmod(0o755)
    doc = yaml.safe_load((ROOT / "config/orchestrator.yaml").read_text())
    doc["paths"]["mac_guard"] = str(guard)
    doc["launchd"] = {"runtime_root": str(rt), "state_dir": str(tmp_path / "state"), "log_dir": str(tmp_path / "state/var/log"),
                      "agents_dir": str(tmp_path / "LA"), "extra_workers": []}
    cfg = tmp_path / "o.yaml"; cfg.write_text(yaml.safe_dump(doc))
    e = {**os.environ, "CHIEF_CONFIG": str(cfg), "CHIEF_LAUNCHCTL": str(ctl), "CHIEF_PYTHON": sys.executable, "CTL_STATE": str(tmp_path / "ctl")}
    e.pop("CHIEF_QUEUE", None)
    return e, tmp_path, guard


def sh(env_, *args):
    return subprocess.run([str(ROOT / "bin/launchd.sh"), *args], env=env_, capture_output=True, text=True, cwd=ROOT)


def test_wrapper_install_status_restart_uninstall_round_trip(env):
    e, tmp, _ = env
    r = sh(e, "install"); assert r.returncode == 0, r.stderr
    assert [x["action"] for x in json.loads(r.stdout)] == ["installed"]
    plist = tmp / "LA/com.copur.chief-orch.den.plist"
    assert plist.exists() and subprocess.run(["plutil", "-lint", str(plist)], capture_output=True).returncode == 0
    d = plistlib.loads(plist.read_bytes())
    assert d["KeepAlive"] == {"SuccessfulExit": False} and d["EnvironmentVariables"]["CHIEF_QUEUE"] == "chief-den"
    assert [x["action"] for x in json.loads(sh(e, "install").stdout)] == ["unchanged"]            # idempotent
    st = sh(e, "status", "--check"); assert st.returncode == 0
    s = {x["slug"]: x for x in json.loads(st.stdout)}
    assert s["den"]["state"] == "running" and s["den"]["pid"] == 777 and s["opf"]["state"] == "off"
    assert [x["action"] for x in json.loads(sh(e, "restart").stdout)] == ["restarted"]
    assert "kickstart -k gui/%d/com.copur.chief-orch.den" % os.getuid() in (tmp / "ctl/calls").read_text()
    assert [x["action"] for x in json.loads(sh(e, "uninstall").stdout)] == ["removed"]
    assert not plist.exists() and sh(e, "status", "--check").returncode == 1
    assert len(list((tmp / "state/var/launchd-backups").glob("*"))) == 1                          # the removed plist was backed up


def test_wrapper_defers_when_mac_guard_is_not_ok_and_writes_nothing(env):
    e, tmp, guard = env
    guard.write_text('#!/bin/sh\necho \'{"ok":false,"reason":"swap 18000"}\'\n')
    r = sh(e, "install"); assert r.returncode == 3 and "swap 18000" in r.stdout
    assert not (tmp / "LA").exists() and not (tmp / "ctl/calls").exists()


def test_wrapper_refuses_a_dirty_runtime_worktree(env):
    e, tmp, _ = env
    rt = tmp / "rt"
    (rt / "a.py").write_text("x=1\n")
    g = lambda *a: subprocess.run(["git", "-C", str(rt), *a], check=True, capture_output=True)
    g("add", "a.py"); g("-c", "user.email=t@x.invalid", "-c", "user.name=t", "commit", "-qm", "b")
    (rt / "a.py").write_text("x=2\n")
    r = sh(e, "install"); assert r.returncode == 4 and "uncommitted" in r.stdout and not (tmp / "LA").exists()


def test_every_generated_plist_passes_plutil_lint():
    c = C.load(env={})
    for w in L.workers(c):
        p = pathlib.Path(os.environ.get("TMPDIR", "/tmp")) / f"lint-{w['slug']}.plist"
        p.write_bytes(L.render(c, w))
        try:
            assert subprocess.run(["plutil", "-lint", str(p)], capture_output=True).returncode == 0
        finally:
            p.unlink()


def test_real_runtime_import_check_passes_and_fails_clearly(env):
    e, tmp, _ = env
    c = C.load(path=e["CHIEF_CONFIG"], env={})
    L._verify_runtime(c, tmp / "rt", ["orchestrator.worker", "orchestrator.workerboot"])
    with pytest.raises(L.RuntimeNotReady, match="cannot import"):
        L._verify_runtime(c, tmp / "rt", ["orchestrator.no_such_module"])


def test_default_guard_parses_the_real_contract_and_fails_closed(env):
    e, tmp, guard = env
    c = C.load(path=e["CHIEF_CONFIG"], env={})
    assert L._guard(c)["ok"] is True
    guard.write_text("#!/bin/sh\necho not-json\n")
    assert L._guard(c)["ok"] is False
    c["paths"]["mac_guard"] = str(tmp / "missing.sh")
    assert L._guard(c)["ok"] is False
