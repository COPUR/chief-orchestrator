"""Unit: the OS-neutral entrypoints and probes of the platform-independent services (module CLIs, the Temporal poller probe,
the web health probe against a real local HTTP server, the default command runner, auto-detection failure)."""
import asyncio, http.server, json, os, pathlib, runpy, subprocess, sys, threading
ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
import pytest
from orchestrator import config as C, health as H, platforms as P, service as S, temporal_probe as T
from orchestrator.platforms import base as B

ENV = {**os.environ, "PYTHONPATH": str(ROOT / "src")}


def run_module(*args):
    return subprocess.run([sys.executable, "-m", *args], capture_output=True, text=True, env=ENV, cwd=ROOT, timeout=60)


def test_module_clis_exit_codes():
    assert run_module("orchestrator.service", "list").returncode == 0
    assert run_module("orchestrator.service", "run", "nope").returncode == 2
    assert run_module("orchestrator.health", "nope").returncode == 2
    p = run_module("orchestrator.platforms", "describe")
    assert p.returncode == 0 and json.loads(p.stdout)["platform"] in P.KINDS


def test_module_mains_via_runpy(monkeypatch, capsys):
    for mod, argv, code in (("orchestrator.service", ["x", "list"], 0), ("orchestrator.health", ["x", "nope"], 2),
                            ("orchestrator.platforms", ["x", "nope"], 2)):
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as e:
            runpy.run_module(mod, run_name="__main__", alter_sys=False)
        assert e.value.code == code


def test_temporal_probe_lists_workflow_and_activity_poller_identities():
    class Svc:
        def __init__(self):
            self.seen = []

        async def describe_task_queue(self, req):
            self.seen.append((req.namespace, req.task_queue.name, req.task_queue_type))
            P_ = type("P", (), {})
            p = P_(); p.identity = f"{len(self.seen)}@host"
            return type("R", (), {"pollers": [p]})()

    class Cl:
        namespace, workflow_service = "agentops", Svc()
    out = asyncio.run(T.pollers(Cl(), "chief-den"))
    assert out == {"workflow": ["1@host"], "activity": ["2@host"]}
    assert {s[1] for s in Cl.workflow_service.seen} == {"chief-den"} and len({s[2] for s in Cl.workflow_service.seen}) == 2


def test_health_default_http_probe_against_a_real_server():
    class H_(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(503 if self.path == "/down" else 302); self.send_header("Location", "/login"); self.end_headers()

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H_)
    t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        assert H._http(base + "/down") == 503
        assert H._http(base + "/") in (200, 302, 404)   # redirect is followed by urllib; any < 500 is healthy
    finally:
        srv.shutdown()


def test_worker_health_default_probes_are_the_temporal_ones(monkeypatch):
    import orchestrator.client as CL, orchestrator.temporal_probe as TP
    async def connect():
        return "client"
    async def pollers(cl, q):
        assert cl == "client"; return {"workflow": ["7@box"], "activity": []}
    monkeypatch.setattr(CL, "connect", connect); monkeypatch.setattr(TP, "pollers", pollers)
    svc = C.load(env={})["services"]["den"]
    monkeypatch.delenv("CHIEF_QUEUE", raising=False)
    r = asyncio.run(H.check(svc, hostname="box"))
    assert r["ok"] is True and r["queue"] == "chief-den"


def test_default_runner_runs_a_real_command():
    rc, out, err = B.default_run([sys.executable, "-c", "print('hi')"])
    assert rc == 0 and out.strip() == "hi" and err == ""


def test_auto_platform_detection_failure_is_unknown_and_keeps_loopback_rule(monkeypatch):
    def boom():
        raise RuntimeError("no probe")
    monkeypatch.setattr(P, "detect", boom)
    c = C.load(env={})
    assert C._resolved_platform(c) == "unknown"
    c["web"]["host"] = "0.0.0.0"
    with pytest.raises(C.ConfigError):
        C._validate(c)


def test_activity_guard_uses_the_platform_adapter_when_no_guard_script(monkeypatch):
    from orchestrator import activities as A

    class Fake:
        def with_runner(self, run):
            self.run = run; return self

        def guard(self):
            return {"ok": False, "reason": "defer: memory", "platform": "container"}
    monkeypatch.setattr(A, "GUARD", None)
    monkeypatch.setattr(P, "current", lambda: Fake())
    assert A.mac_guard() == {"ok": False, "reason": "defer: memory", "platform": "container"}
    monkeypatch.setattr(A, "GUARD", pathlib.Path("/nonexistent/guard.sh"))
    assert A.mac_guard()["platform"] == "container"
