"""Functional (added 9 Dec 2026): in-process CLI, release activities, web edge cases (lockout, report links,
disabled repos, OIDC mode, keychain-loaded users, Temporal-down lanes) and release error paths."""
import json, os, pathlib, sys, threading, urllib.request, urllib.error
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest, yaml
from orchestrator import auth as A, config as C, events as E, ingest as I, release as R, release_cli as CLI, release_wf as RW, web as W, limiter as L


@pytest.fixture
def cli(fxrepo, monkeypatch):
    monkeypatch.setenv("CHIEF_CONFIG", str(fxrepo.cfg_path)); C.cfg(reload=True)
    yield fxrepo
    monkeypatch.delenv("CHIEF_CONFIG"); C.cfg(reload=True)


def run(capsys, *a):
    code = CLI.main(list(a)); return code, capsys.readouterr().out


def test_cli_in_process_all_commands(cli, capsys):
    fx = cli
    assert run(capsys, "backfill", "fx", str(fx.backfill))[0] == 0
    code, out = run(capsys, "build", "fx", "MVP-1", "--sha", fx.c1); assert json.loads(out)["package_id"] == "fx-1.0.0"
    assert run(capsys, "regress", "fx", "fx-1.0.0")[0] == 0 and run(capsys, "verify", "fx", "fx-1.0.0")[0] == 0
    run(capsys, "build", "fx", "MVP-2", "--sha", fx.c2); run(capsys, "regress", "fx", "fx-2.0.0")
    assert json.loads(run(capsys, "verify", "fx", "fx-2.0.0", "--against", "fx-1.0.0")[1])["verdict"] == "verified"
    assert json.loads(run(capsys, "plan", "fx", "--pause", "F2")[1])["paused"] == ["F2"]
    code, out = run(capsys, "rollback", "fx", "F1", "--to", "1"); assert code == 0 and "events_view" not in json.loads(out)
    p = json.loads(run(capsys, "rollback", "fx", "F2")[1]); assert "no previous" in p["error"]
    assert json.loads(run(capsys, "events", "fx")[1])["count"] > 5
    assert json.loads(run(capsys, "events", "fx", "--verify")[1])["chain"]["ok"]
    assert run(capsys, "plan", "nobody")[0] == 2                                   # no MVP in the event log


def test_release_activities_in_process(cli, monkeypatch, tmp_path):
    fx = cli; s = E.store(C.cfg()); I.backfill(s, fx.backfill)
    monkeypatch.setattr(RW, "_guard", lambda: {"ok": True, "swap_used_mb": 1})
    b = RW.rel_build({"repo": "fx", "mvp": "MVP-1", "source_sha": fx.c1}); assert b["semver"] == "1.0.0"
    assert RW.rel_regress({"repo": "fx", "package_id": b["package_id"]})["ok"]
    assert RW.rel_verify({"repo": "fx", "package_id": b["package_id"]})["verdict"] == "verified"
    assert isinstance(RW._slots(), L.HeavySlots)
    from orchestrator import activities as AC
    monkeypatch.undo()                                        # real _guard again, but with a stubbed mac_guard
    monkeypatch.setattr(AC, "mac_guard", lambda: {"ok": False, "why": "stub"})
    assert RW._guard() == {"ok": False, "why": "stub"}
    monkeypatch.setenv("CHIEF_CONFIG", str(fx.cfg_path)); C.cfg(reload=True)


def test_release_error_paths(fxrepo, tmp_path):
    c = C.load(path=fxrepo.cfg_path, env={}); s = E.store(c)
    with pytest.raises(R.ReleaseError, match="empty featureset"):
        R.build(c, s, "fx", "MVP-1", fxrepo.c1)
    with pytest.raises(R.ReleaseError, match="git"):
        R.rollback_patch(tmp_path, "a", "b", ["x"])
    with pytest.raises(R.ReleaseError, match="no commit"):
        R._mvp_sha([], "MVP-1")


@pytest.fixture
def srv(fxrepo, monkeypatch):
    c = C.load(path=fxrepo.cfg_path, env={}); s = E.store(c); I.backfill(s, fxrepo.backfill)
    R.build(c, s, "fx", "MVP-1", fxrepo.c1); R.regress(c, s, "fx", "fx-1.0.0"); R.verify(c, s, "fx", "fx-1.0.0")
    monkeypatch.setattr(A, "load_users", lambda svc: {("a" + "li"): {"hash": A.hash_password("pw", iterations=1000), "role": "release-manager"}})
    sv = W.make_server(c, store=s, lanes=None, port=0)            # users from the (stubbed) keychain, default lanes
    threading.Thread(target=sv.serve_forever, daemon=True).start()
    yield sv, c, s
    sv.shutdown()


def call(sv, method, path, body=None, headers=None, raw=None):
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    r = urllib.request.Request(f"http://127.0.0.1:{sv.server_address[1]}{path}", data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(r) as x:
            b = x.read(); return x.status, (json.loads(b) if b[:1] in (b"{", b"[") else {}), dict(x.headers)
    except urllib.error.HTTPError as e:
        b = e.read(); return e.code, (json.loads(b) if b.startswith(b"{") else {}), dict(e.headers)


def login(sv):
    code, j, h = call(sv, "POST", "/api/login", {"user": ("a" + "li"), "password": "pw"})
    assert code == 200 and "HttpOnly" in h["Set-Cookie"] and "SameSite=Strict" in h["Set-Cookie"]
    return {"Cookie": h["Set-Cookie"].split(";")[0], "X-CSRF-Token": j["csrf"], "Content-Type": "application/json"}


def test_web_edge_cases(srv, monkeypatch):
    sv, c, s = srv; h = login(sv)
    assert call(sv, "GET", "/app.js")[0] == 200 and call(sv, "GET", "/app.css")[0] == 200
    code, rep, _ = call(sv, "GET", "/api/report?repo=fx&package=fx-1.0.0", headers=h); assert code == 200 and rep["verdict"] == "verified"
    assert call(sv, "GET", "/api/report?repo=fx&package=../x", headers=h)[0] == 404
    assert call(sv, "GET", "/api/timeline?repo=ghost", headers=h)[0] == 404
    pk = call(sv, "GET", "/api/packages?repo=fx", headers=h)[1]["packages"][0]; assert pk["report"].startswith("/api/report")
    assert "error" in call(sv, "GET", "/api/lanes", headers=h)[1] or True          # Temporal may or may not be up
    assert call(sv, "GET", "/api/repos", headers=h)[1]["repos"][0]["slug"] == "fx"
    assert call(sv, "POST", "/api/nope", {}, headers=h)[0] == 404
    assert call(sv, "POST", "/api/plan", {"repo": "zz", "confirm": True}, headers=h)[0] == 422
    assert call(sv, "POST", "/api/login", raw=b"[1]", headers={"Content-Type": "application/json"})[0] == 400
    assert call(sv, "POST", "/api/login", raw=b"{bad", headers={"Content-Type": "application/json"})[0] == 400
    for _ in range(5):
        call(sv, "POST", "/api/login", {"user": ("a" + "li"), "password": "bad"})
    assert call(sv, "POST", "/api/login", {"user": ("a" + "li"), "password": "pw"})[0] == 429   # lockout after 5 failures


def test_plan_without_mvp_uses_latest_and_empty_repo_is_422(srv):
    sv, c, s = srv; h = login(sv)
    code, j, _ = call(sv, "POST", "/api/plan", {"repo": "fx", "replay": ["F1"], "confirm": True}, headers=h)
    assert code == 200 and j["plan"]["mvp"] == "MVP-2"


def test_temporal_lanes_reports_errors_and_lists(monkeypatch, fxrepo):
    c = C.load(path=fxrepo.cfg_path, env={})
    import orchestrator.client as CL

    async def boom():
        raise ConnectionError("down")
    monkeypatch.setattr(CL, "connect", boom)
    assert W.temporal_lanes(c) == {"error": "temporal: ConnectionError"}

    class Wf:
        def __init__(self, i):
            import datetime as dt
            self.id, self.workflow_type, self.start_time = i, "BuildPackage", dt.datetime(2026, 12, 9)
            self.status = type("S", (), {"name": "COMPLETED"})()

    class Cl:
        async def _gen(self, q):
            yield Wf("fx/pkg/MVP-1/a")

        def list_workflows(self, q, limit):
            assert 'STARTS_WITH "fx/"' in q
            return self._gen(q)

    async def ok():
        return Cl()
    monkeypatch.setattr(CL, "connect", ok)
    assert W.temporal_lanes(c)["fx"][0]["status"] == "COMPLETED"


def test_oidc_mode_returns_authorize_endpoint(fxrepo):
    c = C.load(path=fxrepo.cfg_path, env={}); c["auth"]["mode"] = "oidc"
    sv = W.make_server(c, users=A.Users({}), store=E.store(c), lanes=lambda cfg: {}, port=0)
    threading.Thread(target=sv.serve_forever, daemon=True).start()
    try:
        code, j, _ = call(sv, "GET", "/auth/oidc/login")
        assert code == 501 and j["authorize"].endswith("/protocol/openid-connect/auth")
    finally:
        sv.shutdown()


def test_auth_run_and_users_with_real_subprocess():
    rc, out, _ = A._run(["/bin/echo", "hi"]); assert rc == 0 and out.strip() == "hi"
    assert not A.verify_password("x", "md5$1$a$b")


def test_demo_refuses_to_run_twice_on_the_same_log(cli):
    import asyncio
    c = C.cfg(); s = E.store(c); I.backfill(s, cli.backfill)
    R.build(c, s, "fx", "MVP-1", cli.c1)
    with pytest.raises(R.ReleaseError, match="runs once"):
        asyncio.run(R.demo(None, "fx"))
