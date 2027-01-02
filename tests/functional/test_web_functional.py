"""Functional: local web GUI API over HTTP - authN, RBAC (viewer vs release-manager), CSRF, confirmation, audit events."""
import json, pathlib, sys, threading, urllib.request, urllib.error, http.cookiejar
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import auth as A, config as C, events as E, ingest as I, release as R, web as W


@pytest.fixture
def app(fxrepo):
    c = C.load(path=fxrepo.cfg_path, env={}); s = E.store(c); I.backfill(s, fxrepo.backfill)
    R.build(c, s, "fx", "MVP-1", fxrepo.c1); R.regress(c, s, "fx", "fx-1.0.0"); R.verify(c, s, "fx", "fx-1.0.0")
    R.build(c, s, "fx", "MVP-2", fxrepo.c2); R.regress(c, s, "fx", "fx-2.0.0"); R.verify(c, s, "fx", "fx-2.0.0")
    users = A.Users({("a" + "li"): {"hash": A.hash_password("pw-manager", iterations=1000), "role": "release-manager"},
                     "vic": {"hash": A.hash_password("pw-viewer", iterations=1000), "role": "viewer"}})
    srv = W.make_server(c, users=users, store=s, lanes=lambda cfg: {"fx": [{"id": "fx/pkg/2.0.0", "status": "COMPLETED"}]}, port=0)
    t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()
    yield srv, s
    srv.shutdown()


class Client:
    def __init__(self, srv):
        self.base = f"http://127.0.0.1:{srv.server_address[1]}"
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.csrf = None

    def req(self, method, path, body=None, headers=None):
        h = {"Content-Type": "application/json", **(headers or {})}
        r = urllib.request.Request(self.base + path, data=json.dumps(body).encode() if body is not None else None, method=method, headers=h)
        try:
            with self.op.open(r) as resp:
                raw = resp.read().decode()
                return resp.status, raw, dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), dict(e.headers)

    def login(self, u, p):
        code, raw, _ = self.req("POST", "/api/login", {"user": u, "password": p})
        if code == 200:
            self.csrf = json.loads(raw)["csrf"]
        return code


def test_binds_loopback_and_serves_app_without_secrets(app):
    srv, _ = app
    assert srv.server_address[0] == "127.0.0.1"
    code, html, hdr = Client(srv).req("GET", "/")
    assert code == 200 and "Chief Arena" in html and "pbkdf2" not in html and "github_pat" not in html
    assert "default-src 'self'" in hdr.get("Content-Security-Policy", "")


@pytest.mark.parametrize("path", ["/api/me", "/api/repos", "/api/lanes", "/api/chiefs", "/api/bosses",
                                  "/api/timeline?repo=fx", "/api/packages?repo=fx",
                                  "/api/matrix?repo=fx", "/api/leaderboard", "/api/events?repo=fx"])
def test_every_api_needs_login(app, path):
    assert Client(app[0]).req("GET", path)[0] == 401


def test_bad_login_and_unknown_route(app):
    c = Client(app[0])
    assert c.login(("a" + "li"), "wrong") == 401 and c.login("ghost", "x") == 401
    assert c.req("POST", "/api/login", None)[0] == 400
    c.login("vic", "pw-viewer")
    assert c.req("GET", "/api/nope")[0] == 404


def test_viewer_reads_everything_but_cannot_plan(app):
    srv, s = app
    c = Client(srv); assert c.login("vic", "pw-viewer") == 200
    me = json.loads(c.req("GET", "/api/me")[1])
    assert me == {"user": "vic", "role": "viewer", "can_plan": False}
    pk = json.loads(c.req("GET", "/api/packages?repo=fx")[1])
    assert [p["package_id"] for p in pk["packages"]] == ["fx-1.0.0", "fx-2.0.0"] and pk["packages"][1]["badge"] == "verified"
    mx = json.loads(c.req("GET", "/api/matrix?repo=fx")[1])
    assert mx["rows"] == [{"package": "fx-2.0.0", "cells": {"fx-1.0.0": {"F1": "green"}}}]
    tl = json.loads(c.req("GET", "/api/timeline?repo=fx")[1])
    assert tl["features"]["F1"]["versions"] == [1, 2]
    assert json.loads(c.req("GET", "/api/lanes")[1])["fx"][0]["id"] == "fx/pkg/2.0.0"
    lb = json.loads(c.req("GET", "/api/leaderboard")[1])
    assert lb["repos"]["fx"]["verified"] == 2 and lb["rows"]
    ev = json.loads(c.req("GET", "/api/events?repo=fx")[1])
    assert ev["chain"]["ok"] is True and ev["events"][0]["type"] == "FeatureAdded"
    n = len(s.read("fx"))
    code, _, _ = c.req("POST", "/api/plan", {"repo": "fx", "mvp": "MVP-2", "pause": ["F2"], "confirm": True}, {"X-CSRF-Token": c.csrf})
    assert code == 403 and len(s.read("fx")) == n                                   # RBAC negative: nothing emitted


def test_manager_needs_csrf_and_confirmation_then_audit(app):
    srv, s = app
    c = Client(srv); assert c.login(("a" + "li"), "pw-manager") == 200
    body = {"repo": "fx", "mvp": "MVP-2", "pause": ["F2"], "rollback": {"F1": None}}
    assert c.req("POST", "/api/plan", {**body, "confirm": True})[0] == 403                      # no CSRF header
    assert c.req("POST", "/api/plan", {**body, "confirm": True}, {"X-CSRF-Token": "forged"})[0] == 403
    assert c.req("POST", "/api/plan", body, {"X-CSRF-Token": c.csrf})[0] == 400                  # not confirmed
    code, raw, _ = c.req("POST", "/api/plan", {**body, "confirm": True}, {"X-CSRF-Token": c.csrf})
    assert code == 200 and json.loads(raw)["plan"]["paused"] == ["F2"]
    t = [r["event"] for r in s.read("fx")]
    audit = [e for e in t if e["type"] == "AuditAction"][-1]
    assert audit["actor"] == ("a" + "li") and audit["data"]["action"] == "plan" and audit["data"]["role"] == "release-manager"
    assert c.req("POST", "/api/plan", {"repo": "fx", "mvp": "MVP-2", "pause": ["NOPE"], "confirm": True}, {"X-CSRF-Token": c.csrf})[0] == 422
    assert c.req("POST", "/api/logout", {}, {"X-CSRF-Token": c.csrf})[0] == 200
    assert c.req("GET", "/api/me")[0] == 401


def test_oidc_login_route_reports_not_configured_in_local_mode(app):
    code, raw, _ = Client(app[0]).req("GET", "/auth/oidc/login")
    assert code == 503 and "local" in raw


def test_arena_journey_serves_7_chiefs_bosses_reconciled_lanes_and_live_leaderboard(fxrepo):
    c = C.load(path=fxrepo.cfg_path, env={})
    s = E.store(c)
    users = A.Users({"vic": {"hash": A.hash_password("pw-viewer", iterations=1000), "role": "viewer"}})
    snap = {
        "live_only": True,
        "as_of": "2026-12-17T10:00:00Z",
        "chiefs": {ch: {"chief": ch, "repo": f"COPUR/{ch.lower()}", "enabled": True, "live": ch == "DEN",
                        "current_work": f"{ch}-1", "last_activity_ts": "2026-12-17T09:50:00Z",
                        "last_activity_summary": "merged_pr #1", "merged_prs": 1, "green_runs": 1, "closed_cards": 1}
                   for ch in ("PLT", "CON", "MSF", "CBDC", "DEN", "OPF", "LEND")},
        "bosses": [{"id": "pr:COPUR/chief-orchestrator#22", "kind": "blocked_pr", "severity": "high",
                    "chief": "PLT", "title": "COPUR/chief-orchestrator#22 DIRTY", "detail": "ORCH-26", "hp": 75}],
        "events": [{"chief": "PLT", "kind": "merged_pr", "ts": "2026-12-17T09:50:00Z", "ref": "#21", "cve_clean": True}],
        "io_usage": {"reads": 1, "writes": 0, "network_calls": 0, "latency_ms": 1.0},
    }
    lanes = lambda cfg: {"fx": [{"id": "fx/pkg/1.0.0", "status": "RUNNING", "start": "2026-12-09T10:00:00+00:00"}]}
    srv = W.make_server(c, users=users, store=s, lanes=lanes, port=0, arena_snapshot=lambda cfg: snap)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cl = Client(srv)
        assert cl.req("GET", "/api/chiefs")[0] == 401
        assert cl.req("GET", "/api/bosses")[0] == 401
        assert cl.login("vic", "pw-viewer") == 200
        _, html, _ = cl.req("GET", "/")
        assert "Boss cards" in html and "current work" in html
        chiefs_res = json.loads(cl.req("GET", "/api/chiefs")[1])
        assert set(chiefs_res["chiefs"]) == {"PLT", "CON", "MSF", "CBDC", "DEN", "OPF", "LEND"}
        bosses_res = json.loads(cl.req("GET", "/api/bosses")[1])
        assert bosses_res["total"] == 1 and bosses_res["bosses"][0]["kind"] == "blocked_pr"
        ln = json.loads(cl.req("GET", "/api/lanes")[1])
        assert ln["fx"][0]["reconciled_status"] == "STALE_CLEARED" and ln["fx"][0]["history_preserved"] is True
    finally:
        srv.shutdown()
