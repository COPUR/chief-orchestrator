"""Unit: LaunchAgent generation for the orchestrator workers: no secrets, correct paths, KeepAlive/throttle settings, which
queues are on and which are off, validation, and the install/uninstall/status/restart plan against a fake launchctl.
Written BEFORE the code (red first)."""
import pathlib, plistlib, subprocess, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest, yaml
from orchestrator import config as C, launchd as L, mask

HOME = str(pathlib.Path.home())


def conf(tmp_path, **launchd):
    doc = yaml.safe_load((pathlib.Path(C.ROOT) / "config/orchestrator.yaml").read_text())
    doc["launchd"] = dict(doc.get("launchd") or {}, agents_dir=str(tmp_path / "LA"), runtime_root=str(tmp_path / "rt"),
                          state_dir=str(tmp_path / "state"), log_dir=str(tmp_path / "state/var/log"), **launchd)
    p = tmp_path / "o.yaml"; p.write_text(yaml.safe_dump(doc))
    return C.load(path=p, env={})


def test_defaults_point_at_the_stable_runtime_worktree_and_shared_state():
    c = C.load(env={})
    ld = c["launchd"]
    assert ld["runtime_root"] == f"{HOME}/grok-handover/worktrees/chief-orch-runtime"
    assert ld["log_dir"] == f"{HOME}/grok-handover/chief-orchestrator/var/log" and ld["label_prefix"] == "com.copur.chief-orch"
    assert ld["throttle_s"] >= 30


def test_workers_are_derived_from_config_used_queues_on_the_rest_off(tmp_path):
    ws = {w["slug"]: w for w in L.workers(conf(tmp_path))}
    assert ws["den"]["enabled"] and ws["den"]["queue"] == "chief-den" and ws["den"]["module"] == "orchestrator.worker"
    assert ws["den"]["label"] == "com.copur.chief-orch.den" and ws["den"]["queue_env"] == "CHIEF_QUEUE"
    cve = ws["security-cve"]
    assert cve["enabled"] and cve["queue"] == "security-cve" and cve["module"] == "orchestrator.rescan_worker"
    assert cve["queue_env"] == "CVE_RESCAN_QUEUE" and cve["label"].endswith(".security-cve")
    off = [s for s, w in ws.items() if not w["enabled"]]
    assert set(off) >= {"con", "opf", "msf", "lend", "cbdc", "plt"} and all(ws[s]["queue"] == f"chief-{s}" for s in off)


def test_plist_has_the_required_launchd_keys_and_paths(tmp_path):
    c = conf(tmp_path); w = {x["slug"]: x for x in L.workers(c)}["den"]
    d = plistlib.loads(L.render(c, w))
    rt = str(tmp_path / "rt")
    assert d["Label"] == "com.copur.chief-orch.den"
    assert d["ProgramArguments"] == [f"{rt}/.venv/bin/python", "-u", "-m", "orchestrator.worker"]
    assert d["WorkingDirectory"] == rt
    assert d["RunAtLoad"] is True and d["KeepAlive"] == {"SuccessfulExit": False}
    assert d["ThrottleInterval"] >= 30 and d["ProcessType"] == "Background" and d["LowPriorityIO"] is True
    log = str(tmp_path / "state/var/log/launchd-den.log")
    assert d["StandardOutPath"] == log and d["StandardErrorPath"] == log
    assert d["EnvironmentVariables"] == {"PATH": c["launchd"]["path"], "PYTHONPATH": f"{rt}/src",
                                         "CHIEF_CONFIG": f"{rt}/config/orchestrator.yaml", "CHIEF_QUEUE": "chief-den",
                                         "CHIEF_LOG_FILE": log}


def test_security_cve_plist_uses_the_rescan_module_and_its_own_queue_env(tmp_path):
    c = conf(tmp_path); w = {x["slug"]: x for x in L.workers(c)}["security-cve"]
    d = plistlib.loads(L.render(c, w))
    assert d["ProgramArguments"][-3:] == ["-u", "-m", "orchestrator.rescan_worker"]
    assert d["EnvironmentVariables"]["CVE_RESCAN_QUEUE"] == "security-cve" and "CHIEF_QUEUE" not in d["EnvironmentVariables"]


def test_plists_never_carry_secrets_or_secret_shaped_values(tmp_path):
    c = conf(tmp_path)
    for w in L.workers(c):
        raw = L.render(c, w).decode()
        assert mask.mask(raw) == raw
        low = raw.lower()
        assert "github_pat" not in low and "ghp_" not in low and "password" not in low and "token" not in low and "secret" not in low


def test_validation_rejects_fast_respawn_bad_slug_and_foreign_module(tmp_path):
    for bad in ({"throttle_s": 5}, {"extra_workers": [{"slug": "Bad Slug", "module": "orchestrator.worker", "queue": "q"}]},
                {"extra_workers": [{"slug": "x", "module": "os.system", "queue": "q"}]},
                {"extra_workers": [{"slug": "x", "module": "orchestrator.worker", "queue": ""}]},
                {"label_prefix": "has space"}):
        with pytest.raises(C.ConfigError):
            conf(tmp_path, **bad)


class FakeCtl:
    """launchctl stand-in: records calls; `loaded` is the set of labels currently bootstrapped."""
    def __init__(self, loaded=()):
        self.calls, self.loaded = [], set(loaded)

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        a = argv[1:]
        rc, out = 0, ""
        if argv[0].endswith("plutil"):
            return subprocess.CompletedProcess(argv, 0, "OK", "")
        if a[0] == "print":
            label = a[1].rsplit("/", 1)[1]
            if label in self.loaded:
                out = f"{a[1]} = {{\n\tstate = running\n\tpid = 4242\n\tlast exit code = 0\n}}"
            else:
                rc = 113
        elif a[0] == "bootstrap":
            self.loaded.add(pathlib.Path(a[2]).stem)
        elif a[0] == "bootout":
            self.loaded.discard(a[1].rsplit("/", 1)[1])
        return subprocess.CompletedProcess(argv, rc, out, "")

    def verbs(self):
        return [c[1] for c in self.calls if not c[0].endswith("plutil")]


@pytest.fixture()
def rt(tmp_path):
    """A stand-in runtime worktree: a git repo with a venv python and an importable orchestrator.worker."""
    r = tmp_path / "rt"; (r / ".venv/bin").mkdir(parents=True)
    (r / ".venv/bin/python").symlink_to(sys.executable)
    (r / "src").mkdir(); (tmp_path / "state/var").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    return r


def api(tmp_path, ctl, **kw):
    return L.Launchd(conf(tmp_path), runner=ctl, uid=501, guard=lambda: {"ok": True}, verify_runtime=lambda c, r: None, **kw)


def test_install_writes_lints_bootstraps_and_kickstarts_each_enabled_worker(tmp_path, rt):
    ctl = FakeCtl(); res = api(tmp_path, ctl).install()
    la = tmp_path / "LA"
    assert sorted(p.name for p in la.glob("*.plist")) == ["com.copur.chief-orch.den.plist", "com.copur.chief-orch.security-cve.plist"]
    assert {r["slug"]: r["action"] for r in res} == {"den": "installed", "security-cve": "installed"}
    assert ctl.verbs().count("bootstrap") == 2 and ctl.verbs().count("kickstart") == 2
    assert ["bootstrap", "gui/501", str(la / "com.copur.chief-orch.den.plist")] in [c[1:] for c in ctl.calls]
    assert any(c[0].endswith("plutil") and c[1] == "-lint" for c in ctl.calls)
    assert (tmp_path / "rt/var").is_symlink() and (tmp_path / "rt/var").resolve() == (tmp_path / "state/var").resolve()
    assert (tmp_path / "state/var/log").is_dir()


def test_install_is_idempotent_unchanged_plists_are_left_alone(tmp_path, rt):
    ctl = FakeCtl(); a = api(tmp_path, ctl); a.install(); ctl.calls.clear()
    res = a.install()
    assert {r["action"] for r in res} == {"unchanged"} and ctl.verbs() == ["print", "print"]
    assert not list((tmp_path / "state/var/launchd-backups").glob("*"))


def test_install_backs_up_a_changed_plist_and_reloads_it(tmp_path, rt):
    ctl = FakeCtl(); a = api(tmp_path, ctl); a.install()
    p = tmp_path / "LA/com.copur.chief-orch.den.plist"; old = plistlib.loads(p.read_bytes()); old["ThrottleInterval"] = 5
    p.write_bytes(plistlib.dumps(old)); ctl.calls.clear()
    res = {r["slug"]: r["action"] for r in a.install()}
    assert res["den"] == "updated" and res["security-cve"] == "unchanged"
    bk = list((tmp_path / "state/var/launchd-backups").glob("com.copur.chief-orch.den.plist.*"))
    assert len(bk) == 1 and plistlib.loads(bk[0].read_bytes())["ThrottleInterval"] == 5
    assert plistlib.loads(p.read_bytes())["ThrottleInterval"] >= 30
    assert "bootout" in ctl.verbs() and "bootstrap" in ctl.verbs()


def test_install_defers_when_mac_guard_says_no_and_touches_nothing(tmp_path, rt):
    ctl = FakeCtl()
    a = L.Launchd(conf(tmp_path), runner=ctl, uid=501, guard=lambda: {"ok": False, "reason": "swap"}, verify_runtime=lambda c, r: None)
    with pytest.raises(L.Deferred):
        a.install()
    assert ctl.calls == [] and not (tmp_path / "LA").exists()


def test_install_refuses_a_missing_or_broken_runtime(tmp_path):
    ctl = FakeCtl()
    with pytest.raises(L.RuntimeNotReady):
        api(tmp_path, ctl).install()   # runtime worktree does not exist
    assert ctl.calls == []


def test_install_refuses_a_dirty_runtime_worktree(tmp_path, rt):
    (rt / "edit.py").write_text("x=1\n")
    git = lambda *a: subprocess.run(["git", "-C", str(rt), *a], check=True, capture_output=True)
    git("add", "-A"); git("-c", "user.email=t@x.invalid", "-c", "user.name=t", "commit", "-qm", "base")
    (rt / "edit.py").write_text("x=2\n")
    with pytest.raises(L.RuntimeNotReady, match="uncommitted"):
        api(tmp_path, FakeCtl()).install()


def test_only_filters_to_one_worker(tmp_path, rt):
    ctl = FakeCtl(); res = api(tmp_path, ctl).install(only="den")
    assert [r["slug"] for r in res] == ["den"] and ctl.verbs().count("bootstrap") == 1


def test_uninstall_boots_out_backs_up_and_removes_only_our_plists(tmp_path, rt):
    ctl = FakeCtl(); a = api(tmp_path, ctl); a.install()
    other = tmp_path / "LA/com.copur.keep-awake.plist"; other.write_text("<plist/>")
    res = a.uninstall()
    assert {r["action"] for r in res} == {"removed"} and other.exists()
    assert not list((tmp_path / "LA").glob("com.copur.chief-orch.*")) and ctl.loaded == set()
    assert len(list((tmp_path / "state/var/launchd-backups").glob("*"))) == 2
    assert {r["action"] for r in a.uninstall()} == {"absent"}   # idempotent


def test_status_reports_state_pid_and_off_workers(tmp_path, rt):
    ctl = FakeCtl(); a = api(tmp_path, ctl); a.install()
    st = {s["slug"]: s for s in a.status()}
    assert st["den"]["state"] == "running" and st["den"]["pid"] == 4242 and st["den"]["queue"] == "chief-den"
    assert st["security-cve"]["loaded"] and st["den"]["last_exit"] == 0
    assert st["opf"]["state"] == "off" and not st["opf"]["loaded"]


def test_status_shows_not_installed(tmp_path, rt):
    st = {s["slug"]: s for s in api(tmp_path, FakeCtl()).status()}
    assert st["den"]["state"] == "not-installed" and st["den"]["pid"] is None


def test_restart_kickstarts_loaded_workers_and_bootstraps_missing_ones(tmp_path, rt):
    ctl = FakeCtl(); a = api(tmp_path, ctl); a.install(only="den"); ctl.calls.clear()
    res = {r["slug"]: r["action"] for r in a.restart()}
    assert res == {"den": "restarted"} or res.get("den") == "restarted"
    assert ["kickstart", "-k", "gui/501/com.copur.chief-orch.den"] in [c[1:] for c in ctl.calls]


def test_cli_prints_json_and_exit_codes(tmp_path, rt, monkeypatch, capsys):
    ctl = FakeCtl()
    monkeypatch.setattr(L, "Launchd", lambda c, **k: L.Launchd.__wrapped__(c, runner=ctl, uid=501, guard=lambda: {"ok": True},
                                                                       verify_runtime=lambda c, r: None) if False else api(tmp_path, ctl))
    assert L.main(["status"]) == 0
    assert "den" in capsys.readouterr().out
    assert L.main(["bogus"]) == 2
