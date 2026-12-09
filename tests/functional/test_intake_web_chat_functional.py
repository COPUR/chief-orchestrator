"""Chat intake in the existing web GUI: login session + CSRF + RBAC (intake.submit for release-manager, viewer may only
read), draft, follow-up questions, explicit confirm, item listing."""
import json, pathlib, sys, threading, urllib.error, urllib.request
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
import intakefx as F
from orchestrator import auth as A, web as W
from orchestrator.intake import chat as CH, core as IC


class Client:
    def __init__(self, base):
        self.base, self.cookie, self.csrf = base, None, None

    def call(self, method, path, body=None, csrf=True):
        h = {"Content-Type": "application/json"}
        if self.cookie:
            h["Cookie"] = self.cookie
        if csrf and self.csrf:
            h["X-CSRF-Token"] = self.csrf
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode() if body is not None else None, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                ck = r.headers.get("Set-Cookie")
                if ck:
                    self.cookie = ck.split(";")[0]
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def login(self, u, p):
        code, j = self.call("POST", "/api/login", {"user": u, "password": p})
        self.csrf = j.get("csrf")
        return code


@pytest.fixture
def gui(tmp_path):
    c = F.make_cfg(tmp_path)
    ctx = F.make_ctx(tmp_path, c)
    started = []
    svc = IC.IntakeService(c, ctx.store, starter=lambda item, actor: started.append(actor) or "wf-1")
    users = A.Users({"rm": {"hash": A.hash_password("pw-rm", iterations=1000), "role": "release-manager"},
                     "vic": {"hash": A.hash_password("pw-v", iterations=1000), "role": "viewer"}})
    srv = W.make_server(c, users=users, store=type("S", (), {"read": lambda self, r: []})(), lanes=lambda cfg: {}, port=0,
                        intake=(svc, CH.ChatSessions(svc)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", started
    srv.shutdown(); srv.server_close()


def test_release_manager_chats_and_confirms(gui):
    base, started = gui
    cl = Client(base); assert cl.login("rm", "pw-rm") == 200
    code, r = cl.call("POST", "/api/intake/chat", {"message": "title: Invoice CSV\nfamily: DEN\nKPI: coverage >= 85"})
    assert code == 200 and r["missing"] == ["acceptance"]
    code, r = cl.call("POST", "/api/intake/chat", {"session": r["session"], "message": F.GHERKIN})
    assert r["complete"]
    assert cl.call("POST", "/api/intake/confirm", {"session": r["session"]})[0] == 400          # no explicit confirm
    code, done = cl.call("POST", "/api/intake/confirm", {"session": r["session"], "confirm": True})
    assert code == 200 and done["submitted"]["status"] == "ready"
    assert started[0]["user"] == "rm" and "intake.submit" in started[0]["roles"]
    code, items = cl.call("GET", "/api/intake/items")
    assert code == 200 and items["items"][0]["source"] == "chat"


def test_viewer_may_list_but_not_chat_and_csrf_required(gui):
    base, _ = gui
    v = Client(base); assert v.login("vic", "pw-v") == 200
    assert v.call("POST", "/api/intake/chat", {"message": "hi"})[0] == 403
    assert v.call("GET", "/api/intake/items")[0] == 200
    rm = Client(base); rm.login("rm", "pw-rm")
    assert rm.call("POST", "/api/intake/chat", {"message": "hi"}, csrf=False)[0] == 403
    assert Client(base).call("POST", "/api/intake/chat", {"message": "hi"})[0] == 401


def test_confirm_with_invalid_draft_returns_422(gui):
    base, _ = gui
    cl = Client(base); cl.login("rm", "pw-rm")
    _, r = cl.call("POST", "/api/intake/chat", {"message": "title: X\nfamily: DEN\npriority: urgent\nKPI: coverage >= 85\n" + F.GHERKIN})
    assert r["complete"]
    code, err = cl.call("POST", "/api/intake/confirm", {"session": r["session"], "confirm": True})
    assert code == 422 and "priority" in err["error"]


def test_lazy_intake_and_refiner_selection(tmp_path):
    c = F.make_cfg(tmp_path)
    app = W.App(c, None, None, None)
    svc, chats = app.intake()
    assert isinstance(chats.refiner, CH.TemplateRefiner) and app.intake()[0] is svc
    c2 = F.make_cfg(tmp_path, {"intake": {"chat": {"refiner": "ollama", "ollama": {"enabled": True}}}})
    r = W._refiner(c2, IC.context(c2))
    assert isinstance(r, CH.OllamaRefiner) and r.client.o["max_retries"] == 0 and r.client.base == "http://127.0.0.1:11434"
