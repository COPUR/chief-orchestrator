"""Functional (added 9 Dec 2026): the single decision/audit seam used by the GUI and the CLI (ready for
feature/agent-aaa's audit.record). RBAC decisions and planner actions reach registered sinks; sink failures are
contained; no separate audit store."""
import json, pathlib, sys, threading, urllib.request, urllib.error
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator import auth as A, config as C, decisions as D, events as E, ingest as I, packages as P, web as W


@pytest.fixture
def sink():
    got = []; D.clear_audit(); D.register_audit(lambda **kw: got.append(kw))
    yield got
    D.clear_audit()


def test_decide_allows_and_denies_and_records(sink):
    assert D.decide({"user": "v", "role": "viewer"}, "read", "/api/me") is True
    assert D.decide({"user": "v", "role": "viewer"}, "plan", "den") is False
    assert [(r["action"], r["outcome"]) for r in sink] == [("read", "allow"), ("plan", "deny")]
    assert D.decide(None, "read", "/x") is False and sink[-1]["actor"] is None


def test_sink_failure_does_not_break_decision(sink):
    def bad(**kw):
        raise RuntimeError("down")
    D.register_audit(bad)
    assert D.decide({"user": "a", "role": "release-manager"}, "plan", "den") is True and len(sink) == 1


def test_planner_action_success_and_error(fxrepo, sink):
    c = C.load(path=fxrepo.cfg_path, env={}); s = E.store(c); I.backfill(s, fxrepo.backfill)
    who = {"user": ("cli:a" + "li"), "role": "release-manager", "via": "cli"}
    p = D.planner_action(c, s, who, "fx", "MVP-2", pause=["F2"])
    last = s.read("fx")[-1]["event"]
    assert last["type"] == "AuditAction" and last["data"]["via"] == "cli" and last["data"]["plan_id"] == p["plan_id"]
    assert sink[-1]["outcome"] == "ok" and sink[-1]["detail"]["plan_id"] == p["plan_id"]
    n = len(s.read("fx"))
    with pytest.raises(P.PlanError):
        D.planner_action(c, s, who, "fx", "MVP-2", pause=["NOPE"])
    assert sink[-1]["outcome"] == "error" and len(s.read("fx")) == n


def test_gui_routes_rbac_through_the_seam(fxrepo, sink):
    c = C.load(path=fxrepo.cfg_path, env={}); s = E.store(c); I.backfill(s, fxrepo.backfill)
    users = A.Users({"vic": {"hash": A.hash_password("pw", iterations=1000), "role": "viewer"}})
    sv = W.make_server(c, users=users, store=s, lanes=lambda cfg: {}, port=0)
    threading.Thread(target=sv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{sv.server_address[1]}"
    try:
        r = urllib.request.urlopen(urllib.request.Request(base + "/api/login", data=json.dumps({"user": "vic", "password": "pw"}).encode(), method="POST"))
        ck, csrf = r.headers["Set-Cookie"].split(";")[0], json.loads(r.read())["csrf"]
        urllib.request.urlopen(urllib.request.Request(base + "/api/timeline?repo=fx", headers={"Cookie": ck}))
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(urllib.request.Request(base + "/api/plan", data=b'{"repo":"fx","confirm":true}', method="POST",
                                                          headers={"Cookie": ck, "X-CSRF-Token": csrf}))
        assert ("read", "allow") in [(x["action"], x["outcome"]) for x in sink]
        assert sink[-1]["action"] == "plan" and sink[-1]["outcome"] == "deny" and sink[-1]["actor"] == "vic"
    finally:
        sv.shutdown()
