"""Unit: the orchestration as platform-independent services (choreography through Temporal only): the service registry in the
one config loader, the container config overlay, the service entrypoint, the health check, and the GUI bind rule.
Written BEFORE the code (red first)."""
import asyncio, json, pathlib, sys
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
import pytest, yaml
from orchestrator import config as C, service as S, health as H

OVERLAY = ROOT / "deploy/config/container.yaml"


def test_service_registry_lists_every_service_with_kind_queue_and_profile():
    sv = C.load(env={})["services"]
    assert set(sv) >= {"den", "security-cve", "release", "janitor", "web"}
    assert sv["den"] == {**sv["den"], "kind": "worker", "module": "orchestrator.worker", "queue": "chief-den", "queue_env": "CHIEF_QUEUE",
                         "profile": "essential", "enabled": True}
    assert sv["security-cve"]["module"] == "orchestrator.rescan_worker" and sv["security-cve"]["queue"] == "security-cve"
    assert sv["security-cve"]["queue_env"] == "CVE_RESCAN_QUEUE" and sv["security-cve"]["profile"] == "essential"
    assert sv["web"]["kind"] == "web" and sv["web"]["profile"] == "gui"
    assert sv["release"]["profile"] == "release" and sv["janitor"]["profile"] == "janitor"
    assert [n for n, s in sv.items() if s["profile"] == "essential"] == ["den", "security-cve"]


def test_service_validation(tmp_path):
    for bad in ({"x": {"kind": "cron"}}, {"Bad Name": {"kind": "worker", "module": "orchestrator.worker", "queue": "q"}},
                {"x": {"kind": "worker", "module": "os.system", "queue": "q"}}, {"x": {"kind": "worker", "module": "orchestrator.worker"}},
                {"x": {"kind": "worker", "module": "orchestrator.worker", "queue": "q", "profile": "Bad Profile"}}):
        p = tmp_path / "o.yaml"; p.write_text(yaml.safe_dump({"services": bad}))
        with pytest.raises(C.ConfigError):
            C.load(path=p, env={})


def test_overlay_file_is_merged_by_the_one_loader(tmp_path):
    ov = tmp_path / "ov.yaml"; ov.write_text(yaml.safe_dump({"temporal": {"target": "chief-orch-temporal:7233"}, "platform": {"kind": "container"}}))
    c = C.load(env={"CHIEF_CONFIG_OVERLAY": str(ov)})
    assert c["temporal"]["target"] == "chief-orch-temporal:7233" and c["platform"]["kind"] == "container"
    assert c["temporal"]["namespace"] == "agentops"          # base file still applies


def test_container_overlay_is_host_independent_and_valid():
    raw = OVERLAY.read_text()
    assert "/Users/" not in raw and "Library" not in raw and "~" not in raw and "keychain" not in raw.lower()
    c = C.load(env={"CHIEF_CONFIG_OVERLAY": str(OVERLAY)})
    assert c["platform"]["kind"] == "container" and c["temporal"]["target"] == "chief-orch-temporal:7233"
    assert c["paths"]["var_dir"] == str(C.ROOT / "var") and c["web"]["host"] == "0.0.0.0"   # /app/var in the image (state volume)
    assert c["paths"]["mac_guard"] is None and c["release"]["pg_host"] and c["release"]["pg_secret"] == "chief.orch.temporal-db"
    assert c["platform"]["secrets_dir"] == "/run/secrets"


def test_platform_section_defaults_and_env():
    c = C.load(env={})
    assert c["platform"]["kind"] == "auto" and c["platform"]["limits"]["load_max"] > 0
    assert C.load(env={"CHIEF_PLATFORM": "linux"})["platform"]["kind"] == "linux"
    with pytest.raises(C.ConfigError):
        C.load(env={"CHIEF_PLATFORM": "beos"})


def test_web_binds_beyond_loopback_only_in_a_container(tmp_path):
    p = tmp_path / "o.yaml"; p.write_text(yaml.safe_dump({"web": {"host": "0.0.0.0"}}))
    with pytest.raises(C.ConfigError, match="loopback"):
        C.load(path=p, env={"CHIEF_PLATFORM": "darwin"})
    assert C.load(path=p, env={"CHIEF_PLATFORM": "container"})["web"]["host"] == "0.0.0.0"


def test_service_run_dispatches_to_the_module_main_with_its_queue(monkeypatch):
    seen = {}

    async def fake_main():
        import os
        seen["q"] = os.environ.get("CHIEF_QUEUE")
    monkeypatch.setattr(S, "_load_main", lambda mod: fake_main)
    monkeypatch.setenv("CHIEF_QUEUE", "placeholder"); monkeypatch.delenv("CHIEF_QUEUE")   # restored (removed) after the test
    monkeypatch.setenv("CHIEF_SERVICE", "placeholder"); monkeypatch.delenv("CHIEF_SERVICE")
    assert S.main(["run", "den"]) == 0 and seen["q"] == "chief-den"


def test_service_run_web_calls_a_sync_main(monkeypatch):
    called = []
    monkeypatch.setattr(S, "_load_main", lambda mod: (lambda: called.append(mod)))
    monkeypatch.setenv("CHIEF_SERVICE", "placeholder"); monkeypatch.delenv("CHIEF_SERVICE")
    assert S.main(["run", "web"]) == 0 and called == ["orchestrator.web"]


def test_disabled_or_missing_module_exits_ex_config(monkeypatch, capsys):
    assert S.main(["run", "janitor"]) == 78           # enabled: false until the janitor branch lands
    assert "disabled" in capsys.readouterr().out
    c = C.load(env={}); c["services"]["janitor"]["enabled"] = True; c["services"]["janitor"]["module"] = "orchestrator.no_such_mod"
    monkeypatch.setattr(S.C, "load", lambda *a, **k: c)
    assert S.main(["run", "janitor"]) == 78


def test_unknown_service_and_usage():
    assert S.main(["run", "nope"]) == 2 and S.main([]) == 2 and S.main(["list"]) == 0


def test_worker_health_needs_temporal_and_this_hosts_poller(monkeypatch):
    async def pollers_ok(c, q):
        return {"workflow": ["7@thishost"], "activity": ["7@thishost"]}

    async def pollers_other(c, q):
        return {"workflow": ["9@otherhost"], "activity": []}

    async def connect_ok():
        return object()

    async def connect_down():
        raise RuntimeError("Failed client connect")
    svc = C.load(env={})["services"]["den"]
    assert asyncio.run(H.check(svc, connect=connect_ok, pollers=pollers_ok, hostname="thishost"))["ok"] is True
    r = asyncio.run(H.check(svc, connect=connect_ok, pollers=pollers_other, hostname="thishost"))
    assert r["ok"] is False and "no poller" in r["reason"]
    r = asyncio.run(H.check(svc, connect=connect_down, pollers=pollers_ok, hostname="thishost"))
    assert r["ok"] is False and "temporal" in r["reason"].lower()


def test_web_health_is_an_http_probe(monkeypatch):
    svc = C.load(env={})["services"]["web"]
    assert asyncio.run(H.check(svc, http=lambda url: 200))["ok"] is True
    assert asyncio.run(H.check(svc, http=lambda url: 503))["ok"] is False

    def boom(url):
        raise OSError("refused")
    assert asyncio.run(H.check(svc, http=boom))["ok"] is False


def test_health_cli_exit_codes(monkeypatch, capsys):
    async def fake(svc, **k):
        return {"ok": svc["name"] == "den", "reason": "x"}
    monkeypatch.setattr(H, "check", fake)
    assert H.main(["den"]) == 0 and H.main(["security-cve"]) == 1 and H.main(["nope"]) == 2
    assert json.loads(capsys.readouterr().out.strip().splitlines()[0])["ok"] is True


def test_pg_store_uses_tcp_psql_with_the_password_only_in_env_when_pg_host_is_set(monkeypatch):
    from orchestrator import events as E, platforms as P
    seen = {}

    class R:
        returncode, stdout, stderr = 0, "1\x1fabc\n", ""

    def fake_run(cmd, **k):
        seen["cmd"], seen["env"] = cmd, k.get("env"); return R()
    monkeypatch.setattr(E.subprocess, "run", fake_run)

    class Sec:
        def secret(self, name, account=None):
            return "pw-123456789"
    monkeypatch.setattr(P, "current", lambda: Sec())
    c = C.load(env={"CHIEF_CONFIG_OVERLAY": str(OVERLAY)})
    st = E.PgStore(c); st._psql(["-v", "repo=x"], "select 1")
    assert seen["cmd"][:5] == ["psql", "-h", c["release"]["pg_host"], "-p", str(c["release"]["pg_port"])]
    assert "pw-123456789" not in " ".join(seen["cmd"]) and seen["env"]["PGPASSWORD"] == "pw-123456789"
    st = E.PgStore(C.load(env={})); st._psql([], "select 1")
    assert seen["cmd"][:3] == ["docker", "exec", "-i"] and seen["env"] is None
    c2 = C.load(env={"CHIEF_CONFIG_OVERLAY": str(OVERLAY)}); c2["release"]["pg_secret"] = None
    E.PgStore(c2)._psql([], "select 1")
    assert "PGPASSWORD" not in seen["env"] or seen["env"]["PGPASSWORD"] != "pw-123456789"
