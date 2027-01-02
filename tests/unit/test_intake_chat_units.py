"""Chat intake: deterministic follow-up questions until title, family, linted Gherkin and KPIs exist; submit only on an
explicit confirm; optional local-model refiner falls back to the template."""
import pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import pytest
import intakefx as F
from orchestrator.intake import chat as CH, core as IC

IDENT = {"user": "a" "li", "roles": ["intake.submit"], "via": "gui"}


@pytest.fixture
def chats(tmp_path):
    c = F.make_cfg(tmp_path)
    svc = IC.IntakeService(c, F.make_ctx(tmp_path, c).store)
    return CH.ChatSessions(svc)


def test_conversation_asks_in_order_and_confirms(chats):
    r = chats.turn(None, "a" "li", "We need CSV export")
    sid = r["session"]
    assert r["missing"] == ["title", "family", "acceptance", "kpis"] and "called" in r["reply"]
    r = chats.turn(sid, "a" "li", "CSV export for invoices")
    assert r["draft"]["title"] == "CSV export for invoices" and "family" in r["reply"] and "DEN" in r["reply"]
    r = chats.turn(sid, "a" "li", "den")
    assert r["draft"]["family"] == "DEN" and "Gherkin" in r["reply"] and "Given" in r["reply"]
    r = chats.turn(sid, "a" "li", "Feature: x\n  Scenario: y\n    Given a\n")
    assert "no Then step" in r["reply"] and r["lint"]["ok"] is False
    r = chats.turn(sid, "a" "li", F.GHERKIN)
    assert r["missing"] == ["kpis"] and "measure op target" in r["reply"]
    r = chats.turn(sid, "a" "li", "coverage >= 85\nexport_ms < 500\nnot a kpi")
    assert r["complete"] and len(r["draft"]["kpis"]) == 2 and "Confirm" in r["reply"]
    with pytest.raises(PermissionError):
        chats.confirm(sid, "a" "li", "yes", IDENT)
    done = chats.confirm(sid, "a" "li", True, IDENT)
    assert done["submitted"]["status"] == "ready" and done["submitted"]["id"].startswith("wi-")


def test_fields_in_one_message_and_figma_refs(chats):
    msg = ("title: Pay page\nfamily: den\npriority: high\ndescription: d\nfigma: https://www.figma.com/design/FIGMAFAKEFILE0000000/x?node-id=1-2\n"
           "KPI: coverage >= 85\n```gherkin\n" + F.GHERKIN + "```\nalso https://www.figma.com/design/FIGMAFAKEFILE0000000/y")
    r = chats.turn(None, "a" "li", msg)
    assert r["complete"] and r["draft"]["priority"] == "high" and len(r["draft"]["design_refs"]) == 2


def test_incomplete_confirm_bad_input_and_turn_cap(chats):
    r = chats.turn(None, "a" "li", "title: only a title")
    assert chats.confirm(r["session"], "a" "li", True, IDENT)["submitted"] is None
    assert "Please write" in chats.turn(r["session"], "a" "li", "  ")["reply"]
    assert "Please write" in chats.turn(r["session"], "a" "li", None)["reply"]
    chats.max_turns = 3
    assert "too long" in chats.turn(r["session"], "a" "li", "x")["reply"]


def test_sessions_are_per_user_and_expire(tmp_path):
    c = F.make_cfg(tmp_path)
    now = [1000.0]
    ch = CH.ChatSessions(IC.IntakeService(c, F.make_ctx(tmp_path, c).store), ttl_s=10, clock=lambda: now[0])
    sid = ch.turn(None, "a" "li", "title: A")["session"]
    assert ch.turn(sid, "mallory", "hi")["session"] != sid       # another user cannot continue the owner's session
    now[0] += 11
    assert ch.turn(sid, "a" "li", "hi")["session"] != sid            # expired


class FakeClient:
    def __init__(self, content=None, boom=False):
        self.content, self.boom, self.calls = content, boom, []

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        if self.boom:
            raise RuntimeError("down")
        return {"message": {"content": self.content}}


def test_ollama_refiner_fills_gaps_and_falls_back():
    import json
    fc = FakeClient(json.dumps({"title": "From model", "family": "DEN", "acceptance": F.GHERKIN,
                                "kpis": [{"measure": "coverage", "op": ">=", "target": 85}, {"bad": 1}]}))
    r = CH.OllamaRefiner(fc, "llama3.1:8b")
    d = r.extract({}, "please", None, {"DEN": {}})
    assert d["title"] == "From model" and len(d["kpis"]) == 1 and fc.calls[0][1] == "/api/chat" and fc.calls[0][2]["format"] == "json"
    d2 = r.extract({"title": "Mine"}, "title: Kept", None, {})
    assert d2["title"] == "Kept"
    bad = CH.OllamaRefiner(FakeClient(boom=True), "m")
    assert bad.extract({}, "title: T", None, {})["title"] == "T" and bad.fallbacks == 1
