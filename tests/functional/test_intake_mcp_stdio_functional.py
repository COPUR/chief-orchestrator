"""MCP over stdio in a real subprocess (python -m orchestrator.intake.mcp): the agent token comes from the env var named in
config, is checked against the hashed registry, and the five tools work end to end; without a token every call is refused."""
import json, os, pathlib, subprocess, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import intakefx as F
from orchestrator.intake import mcp as MC, tokens as T


def run_session(tmp_path, token, msgs):
    c_path = tmp_path / "orchestrator.test.yaml"
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("CHIEF_")}, "PYTHONPATH": str(F.ROOT / "src"), "CHIEF_CONFIG": str(c_path)}
    if token:
        env["CHIEF_INTAKE_MCP_TOKEN"] = token
    inp = "\n".join(json.dumps(m) for m in msgs) + "\n"
    p = subprocess.run([sys.executable, "-m", "orchestrator.intake.mcp"], input=inp, capture_output=True, text=True, env=env, timeout=60, cwd=F.ROOT)
    assert p.returncode == 0, p.stderr[-500:]
    assert (token or "cio_") not in p.stderr
    return [json.loads(l) for l in p.stdout.splitlines()]


def test_stdio_session_with_and_without_token(tmp_path):
    F.make_cfg(tmp_path)
    tok, entry = T.mint("stdio-agent", ["intake.submit", "intake.read"])
    F.put_secret(tmp_path, "chief.orch.intake-mcp-tokens", json.dumps({"agents": entry}))
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "submit_work_item", "arguments": {
                "source_id": "s1", "title": "Stdio", "family": "DEN", "acceptance": F.GHERKIN, "kpis": F.KPIS}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "list_work_items", "arguments": {}}}]
    out = run_session(tmp_path, tok, msgs)
    assert [o["id"] for o in out] == [1, 2, 3, 4]
    assert len(out[1]["result"]["tools"]) == 5   # submit+read roles cover all five tools
    assert out[2]["result"]["structuredContent"]["status"] == "ready"
    assert out[3]["result"]["structuredContent"]["items"][0]["source"] == "mcp"
    denied = run_session(tmp_path, None, msgs[:3])
    assert denied[1]["error"]["code"] == MC.UNAUTHENTICATED
