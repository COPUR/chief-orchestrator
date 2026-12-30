"""Optional local-model refiner against a LOCAL fake Ollama server (loopback); off by default; falls back on errors."""
import json, pathlib, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import intakefx as F
from orchestrator import web as W
from orchestrator.intake import chat as CH, core as IC


def test_ollama_refiner_over_http(tmp_path):
    content = json.dumps({"title": "Model title", "family": "DEN", "acceptance": F.GHERKIN, "kpis": F.KPIS})
    srv = F.FakeServer({("POST", "/api/chat"): (200, {"message": {"role": "assistant", "content": content}, "done": True})})
    try:
        c = F.make_cfg(tmp_path, {"intake": {"chat": {"refiner": "ollama", "ollama": {"enabled": True, "url": srv.url}}}})
        r = W._refiner(c, IC.context(c))
        ch = CH.ChatSessions(IC.IntakeService(c, F.make_ctx(tmp_path, c).store), refiner=r)
        out = ch.turn(None, ("a" + "li"), "please make invoices exportable")
        assert out["complete"] and out["draft"]["title"] == "Model title"
        body = json.loads(srv.calls[0]["body"])
        assert body["model"] == "llama3.1:8b" and body["stream"] is False
    finally:
        srv.close()
    down = W._refiner(c, IC.context(c))      # server gone: template answers, one fallback recorded
    ch = CH.ChatSessions(IC.IntakeService(c, F.make_ctx(tmp_path, c).store), refiner=down)
    assert ch.turn(None, ("a" + "li"), "title: Still works")["draft"]["title"] == "Still works" and down.fallbacks == 1
