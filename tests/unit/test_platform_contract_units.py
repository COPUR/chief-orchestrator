"""Contract: every platform adapter (darwin, linux, container/cgroup) meets the SAME expectations for resource probes, the
heavy-work guard, disk usage, the secret source and process supervision. Host specifics live only behind this interface; the
core never imports an OS-specific module. Written BEFORE the adapters (red first)."""
import json, os, pathlib, subprocess, sys
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
import pytest
from orchestrator import platforms as P

LIMITS = {"load_max": 80.0, "mem_free_min_pct": 25.0, "swap_free_min_mb": 256.0}
GiB = 1024 ** 3


# ---------------------------------------------------------------- fakes: one healthy and one pressured host per adapter
def darwin_runner(free_pct, swap_free_mb, load=3.5, secrets=None):
    secrets = secrets or {}

    def run(cmd, **k):
        if cmd[:3] == ["sysctl", "-n", "vm.loadavg"]:
            return 0, f"{{ {load} 2.00 1.00 }}\n", ""
        if cmd[:1] == ["memory_pressure"]:
            return 0, f"The system has 34359738368 (8388608 pages with a page size of 4096).\nSystem-wide memory free percentage: {free_pct}%\n", ""
        if cmd[:3] == ["sysctl", "-n", "vm.swapusage"]:
            return 0, f"total = 2048.00M  used = {2048 - swap_free_mb:.2f}M  free = {swap_free_mb:.2f}M  (encrypted)\n", ""
        if cmd[:2] == ["security", "find-generic-password"]:
            svc = cmd[cmd.index("-s") + 1]
            return (0, secrets[svc] + "\n", "") if svc in secrets else (44, "", "The specified item could not be found")
        raise AssertionError(f"unexpected command {cmd}")
    return run


def linux_root(tmp_path, avail_kb, swap_free_kb, load=3.5, secrets=None, total_kb=32 * 1024 * 1024):
    r = tmp_path / "linuxroot"
    (r / "proc").mkdir(parents=True, exist_ok=True)
    (r / "proc/loadavg").write_text(f"{load} 2.00 1.00 2/300 12345\n")
    (r / "proc/meminfo").write_text(f"MemTotal: {total_kb} kB\nMemFree: 100 kB\nMemAvailable: {avail_kb} kB\n"
                                    f"SwapTotal: 2097152 kB\nSwapFree: {swap_free_kb} kB\n")
    sd = r / "run/secrets"; sd.mkdir(parents=True, exist_ok=True)
    for k, v in (secrets or {}).items():
        (sd / k).write_text(v + "\n")
    return r


def container_root(tmp_path, limit, current, swap_max="max", swap_cur=0, load=3.5, secrets=None):
    r = linux_root(tmp_path, avail_kb=30 * 1024 * 1024, swap_free_kb=2_000_000, load=load, secrets=secrets)
    cg = r / "sys/fs/cgroup"; cg.mkdir(parents=True, exist_ok=True)
    (cg / "memory.max").write_text(f"{limit}\n"); (cg / "memory.current").write_text(f"{current}\n")
    (cg / "memory.swap.max").write_text(f"{swap_max}\n"); (cg / "memory.swap.current").write_text(f"{swap_cur}\n")
    return r


def make(kind, tmp_path, healthy=True, secrets=None):
    if kind == "darwin":
        return P.darwin.Darwin(run=darwin_runner(60 if healthy else 9, 1500 if healthy else 100, secrets=secrets), guard_script=None)
    if kind == "linux":
        return P.linux.Linux(root=linux_root(tmp_path, avail_kb=(20 if healthy else 2) * 1024 * 1024, swap_free_kb=2_000_000 if healthy else 100,
                                             secrets=secrets), env={})
    return P.container.Container(root=container_root(tmp_path, limit=4 * GiB, current=int((1 if healthy else 3.8) * GiB), secrets=secrets), env={})


KINDS = ["darwin", "linux", "container"]


@pytest.mark.parametrize("kind", KINDS)
def test_resources_have_one_shape_on_every_platform(kind, tmp_path):
    r = make(kind, tmp_path).resources()
    assert set(r) >= {"load1", "mem_free_pct", "swap_used_mb", "swap_free_mb"}
    assert isinstance(r["load1"], float) and 0 <= r["mem_free_pct"] <= 100


@pytest.mark.parametrize("kind", KINDS)
def test_guard_says_ok_on_a_healthy_host_with_the_mac_guard_shape(kind, tmp_path):
    g = make(kind, tmp_path).guard(LIMITS)
    assert g["ok"] is True and g["reason"].startswith("safe")
    assert set(g) >= {"ok", "load1", "free_pct", "swap_used_mb", "reason", "platform"} and g["platform"] == kind


@pytest.mark.parametrize("kind", KINDS)
def test_guard_defers_under_memory_pressure(kind, tmp_path):
    g = make(kind, tmp_path, healthy=False).guard(LIMITS)
    assert g["ok"] is False and ("memory" in g["reason"] or "swap" in g["reason"])


@pytest.mark.parametrize("kind", KINDS)
def test_guard_defers_on_load(kind, tmp_path):
    a = make(kind, tmp_path)
    g = a.guard(dict(LIMITS, load_max=1.0))
    assert g["ok"] is False and "load" in g["reason"]


@pytest.mark.parametrize("kind", KINDS)
def test_disk_usage_shape(kind, tmp_path):
    d = make(kind, tmp_path).disk(tmp_path)
    assert set(d) == {"total", "used", "free", "pct_used"} and d["total"] >= d["free"] >= 0 and 0 <= d["pct_used"] <= 100


@pytest.mark.parametrize("kind", KINDS)
def test_secret_source_returns_the_value_or_none_and_never_shows_it(kind, tmp_path):
    tok = "github_pat_" + "Zz9" * 10
    a = make(kind, tmp_path, secrets={"chief.den.github-pat": tok})
    assert a.secret("chief.den.github-pat") == tok
    assert a.secret("chief.none") is None
    assert tok not in repr(a) and tok not in json.dumps(a.describe())


@pytest.mark.parametrize("kind", KINDS)
def test_supervision_is_described(kind, tmp_path):
    d = make(kind, tmp_path).describe()
    assert d["platform"] == kind and d["supervisor"] in {"launchd", "systemd-or-external", "container-runtime"}


def test_env_secret_overrides_for_linux_and_container(tmp_path):
    env = {"CHIEF_SECRET_CHIEF_DEN_GITHUB_PAT": "fromenv"}
    assert P.linux.Linux(root=linux_root(tmp_path, 1, 1), env=env).secret("chief.den.github-pat") == "fromenv"
    assert P.container.Container(root=container_root(tmp_path, "max", 1), env=env).secret("chief.den.github-pat") == "fromenv"


def test_container_without_a_memory_limit_falls_back_to_meminfo(tmp_path):
    r = P.container.Container(root=container_root(tmp_path, "max", GiB), env={}).resources()
    assert 90 <= r["mem_free_pct"] <= 100            # 30 GiB available of 32 GiB


def test_container_swap_limit_counts(tmp_path):
    a = P.container.Container(root=container_root(tmp_path, 4 * GiB, GiB, swap_max=512 * 1024 * 1024, swap_cur=500 * 1024 * 1024), env={})
    g = a.guard(LIMITS)
    assert g["ok"] is False and "swap" in g["reason"]


def test_darwin_uses_the_tuned_mac_guard_script_when_configured(tmp_path):
    s = tmp_path / "mg.sh"; s.write_text("#!/bin/sh\n"); s.chmod(0o755)
    seen = []
    d = P.darwin.Darwin(run=lambda cmd, **k: (seen.append(cmd) or (0, 'noise\n{"ok":true,"reason":"safe: x"}\n', "")), guard_script=str(s))
    g = d.guard(LIMITS)
    assert seen == [[str(s)]] and g == {"ok": True, "reason": "safe: x"}     # the script's own JSON, unchanged (parity)
    d = P.darwin.Darwin(run=lambda cmd, **k: (3, "garbage", ""), guard_script=str(s))
    assert d.guard(LIMITS) == {"ok": False, "reason": "unparsed"}


def test_darwin_keychain_command_is_exact_with_and_without_account():
    seen = []
    d = P.darwin.Darwin(run=lambda cmd, **k: (seen.append(cmd) or (0, "v\n", "")), guard_script=None)
    assert d.secret("svc") == "v" and d.secret("svc", account="local") == "v"
    assert seen == [["security", "find-generic-password", "-s", "svc", "-w"],
                    ["security", "find-generic-password", "-s", "svc", "-a", "local", "-w"]]


def test_unreadable_probes_fail_closed(tmp_path):
    bad = P.darwin.Darwin(run=lambda cmd, **k: (1, "", "boom"), guard_script=None)
    assert bad.guard(LIMITS)["ok"] is False
    empty = tmp_path / "empty"; empty.mkdir()
    assert P.linux.Linux(root=empty, env={}).guard(LIMITS)["ok"] is False
    assert P.container.Container(root=empty, env={}).guard(LIMITS)["ok"] is False


# ---------------------------------------------------------------- selection by config, auto-detection, isolation of the core
def test_select_by_config_kind(tmp_path):
    for kind, cls in (("darwin", "Darwin"), ("linux", "Linux"), ("container", "Container")):
        a = P.select({"platform": {"kind": kind, "secrets_dir": "/run/secrets", "limits": LIMITS}, "paths": {"mac_guard": "/nope"}})
        assert type(a).__name__ == cls


def test_auto_detects_container_linux_and_darwin(tmp_path):
    (tmp_path / ".dockerenv").write_text("")
    assert P.detect(sys_platform="linux", root=tmp_path) == "container"
    (tmp_path / ".dockerenv").unlink()
    assert P.detect(sys_platform="linux", root=tmp_path) == "linux"
    assert P.detect(sys_platform="darwin", root=tmp_path) == "darwin"
    with pytest.raises(P.PlatformError):
        P.detect(sys_platform="win32", root=tmp_path)


def test_unknown_kind_is_rejected():
    with pytest.raises(P.PlatformError):
        P.select({"platform": {"kind": "solaris"}, "paths": {}})


def test_current_is_cached_and_reset(monkeypatch):
    monkeypatch.setenv("CHIEF_PLATFORM", "linux")
    P.reset()
    a = P.current(); assert a is P.current() and a.name == "linux"
    P.reset()


def test_core_never_imports_an_os_specific_adapter():
    code = ("import sys; sys.path.insert(0, 'src');"
            "import orchestrator.activities, orchestrator.workflows, orchestrator.worker, orchestrator.web, orchestrator.auth,"
            " orchestrator.limiter, orchestrator.release, orchestrator.service, orchestrator.health;"
            "bad=[m for m in sys.modules if m.startswith('orchestrator.platforms.') or m == 'orchestrator.launchd'];"
            "print(bad); sys.exit(1 if bad else 0)")
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True,
                       env={**os.environ, "CHIEF_PLATFORM": "linux"})
    assert r.returncode == 0, r.stdout + r.stderr


def test_guard_cli_prints_the_mac_guard_json_contract(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("CHIEF_PLATFORM", "linux"); P.reset()
    monkeypatch.setattr(P, "current", lambda: P.linux.Linux(root=linux_root(tmp_path, 20 * 1024 * 1024, 2_000_000), env={}))
    rc = P.main(["guard"])
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc == 0 and out["ok"] is True
    monkeypatch.setattr(P, "current", lambda: P.linux.Linux(root=linux_root(tmp_path / "b", 1024, 10), env={}))
    assert P.main(["guard"]) == 3
    assert P.main(["describe"]) == 0 and P.main(["nope"]) == 2
    P.reset()


def test_base_adapter_is_abstract_and_runner_neutral(tmp_path):
    b = P.Platform()
    for call in (lambda: b.resources(), lambda: b.secret("x"), lambda: P.Platform.from_config({})):
        with pytest.raises(NotImplementedError):
            call()
    assert b.with_runner(lambda *a, **k: None) is b and b.guard()["ok"] is False and "probe failed" in b.guard()["reason"]
    assert repr(b) == "<Platform platform=base>"


def test_linux_and_container_from_config_and_runner_are_neutral():
    c = {"platform": {"kind": "linux", "secrets_dir": "/s", "limits": {"load_max": 5.0}}, "paths": {}}
    a = P.linux.Linux.from_config(c)
    assert a.secrets_dir == "/s" and a.limits["load_max"] == 5.0 and a.with_runner(None) is a
    d = P.darwin.Darwin.from_config({"platform": {}, "paths": {"mac_guard": "/x"}})
    assert d.guard_script == "/x" and d.with_runner(lambda *a, **k: (0, "", "")).guard_script == "/x"


def test_export_env_quotes_values_and_skips_missing_and_preset(monkeypatch):
    tok = "github_pat_" + "Q1" * 15
    fake = P.darwin.Darwin(run=darwin_runner(60, 1500, secrets={"chief.den.github-pat": tok, "chief.orch.web-users": "{\"a\": 1}"}),
                           guard_script=None)
    monkeypatch.setenv("CHIEF_LOCKS_DIR", "/preset")
    c = {"deploy": {"state_dir": "/s d", "locks_dir": "/l"},
         "platform": {"secrets": ["chief.den.github-pat", "chief.orch.web-users@local", "chief.none"]}}
    lines = P.export_env(c, fake)
    assert "export CHIEF_STATE_DIR='/s d'" in lines and not any(l.startswith("export CHIEF_LOCKS_DIR") for l in lines)
    assert f"export CHIEF_SECRET_CHIEF_DEN_GITHUB_PAT={tok}" in lines
    assert any(l.startswith("export CHIEF_SECRET_CHIEF_ORCH_WEB_USERS='") for l in lines)
    assert not any("CHIEF_NONE" in l for l in lines)


def test_export_env_cli(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(P, "current", lambda: P.linux.Linux(root=linux_root(tmp_path, 1, 1, secrets={"chief.den.github-pat": "v1"}), env={}))
    assert P.main(["export-env"]) == 0
    assert "export CHIEF_SECRET_CHIEF_DEN_GITHUB_PAT=v1" in capsys.readouterr().out
