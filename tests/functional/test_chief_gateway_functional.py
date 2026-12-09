"""Functional: the chief gateway as a chief really runs it, a stdio MCP server process started from the onboarding MCP
config, plus the after-turn hook CLI (heartbeat + next_work) and the token minting CLI. The token reaches the process
only through the vault (a mounted secret file here; the macOS keychain on the Mac) named by an env var, never in config."""
import json, os, pathlib, subprocess, sys
import pytest
import yaml
from orchestrator.chiefs import tokens as T, registry as R, hook as HK

ROOT = pathlib.Path(__file__).resolve().parents[2]


@pytest.fixture()
def env(tmp_path):
    tok, entry = T.mint("den-chief", "DEN", ["chief.self"])
    sec = tmp_path / "secrets"; sec.mkdir()
    (sec / "chief.orch.chief-tokens").write_text(json.dumps({"chiefs": entry}))
    (sec / "chief.den.orch-token").write_text(tok)
    base = yaml.safe_load((ROOT / "config/orchestrator.yaml").read_text())
    base.setdefault("intake", {})["secrets"] = {"dir": str(sec), "keychain": False, "env_prefix": "CHIEF_SECRET_"}
    base["chiefs"] = {**base.get("chiefs", {}), "store_dir": str(tmp_path / "chiefs")}
    cfgp = tmp_path / "c.yaml"; cfgp.write_text(yaml.safe_dump(base))
    e = {"PATH": os.environ["PATH"], "PYTHONPATH": str(ROOT / "src"), "CHIEF_CONFIG": str(cfgp),
         "CHIEF_GATEWAY_TOKEN_SECRET": "chief.den.orch-token", "HOME": str(tmp_path)}
    return type("E", (), dict(env=e, tok=tok, tmp=tmp_path, cfgp=cfgp))


def rpc(env, msgs, extra=None):
    p = subprocess.run([sys.executable, "-m", "orchestrator.chiefs.gateway"], input="".join(json.dumps(m) + "\n" for m in msgs),
                       capture_output=True, text=True, env={**env.env, **(extra or {})}, timeout=60)
    return [json.loads(l) for l in p.stdout.splitlines() if l.strip()], p


REG = {"chief_id": "den-chief", "family": "DEN", "task_queue": "chief-den", "capabilities": ["tdd", "bdd"],
       "kaneo_user": "FP3XXQXgsueYPRTktCuoxuanTJsbiNjw", "identity_ref": "keychain:chief.den.orch-token"}


def test_stdio_gateway_register_heartbeat_list(env):
    out, p = rpc(env, [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                       {"jsonrpc": "2.0", "method": "notifications/initialized"},
                       {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "register_chief", "arguments": REG}},
                       {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "heartbeat", "arguments": {}}},
                       {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "list_chiefs", "arguments": {}}}])
    assert p.returncode == 0, p.stderr
    assert [o["id"] for o in out] == [1, 2, 3, 4]
    assert out[1]["result"]["structuredContent"]["status"] == "live"
    assert out[2]["result"]["structuredContent"]["healthy"] is True
    assert out[3]["result"]["structuredContent"]["chiefs"][0]["chief_id"] == "den-chief"
    assert env.tok not in p.stdout + p.stderr
    reg = R.ChiefRegistry(env.tmp / "chiefs", ttl_s=900)
    assert reg.get("den-chief")["status"] == "live"


def test_stdio_gateway_without_a_valid_token_is_unauthenticated(env):
    out, p = rpc(env, [{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_chiefs", "arguments": {}}}, "x"],
                 extra={"CHIEF_GATEWAY_TOKEN_SECRET": "missing.secret"})
    assert out[0]["error"]["code"] == -32001
    assert out[1]["error"]["code"] == -32600


def test_stdio_gateway_parse_error(env):
    p = subprocess.run([sys.executable, "-m", "orchestrator.chiefs.gateway"], input="{bad\n\n", capture_output=True, text=True, env=env.env, timeout=60)
    assert json.loads(p.stdout.splitlines()[0])["error"]["code"] == -32700


def test_hook_heartbeats_and_pulls_next_work(env):
    rpc(env, [{"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "register_chief", "arguments": REG}}])
    reg = R.ChiefRegistry(env.tmp / "chiefs", ttl_s=900)
    reg.enqueue_work("den-chief", {"card_key": "DEN-901", "workflow_id": "card-DEN-901", "title": "Nine", "orders": "/o/DEN-901.md"})
    p = subprocess.run([sys.executable, "-m", "orchestrator.chiefs.hook", "--family", "DEN"], capture_output=True, text=True, env=env.env, timeout=60)
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout)
    assert out["heartbeat"]["healthy"] is True and out["next_work"]["work"]["card_key"] == "DEN-901"
    assert "DEN-901" in out["message"] and "complete_work" in out["message"]
    p2 = subprocess.run([sys.executable, "-m", "orchestrator.chiefs.hook", "--family", "DEN"], capture_output=True, text=True, env=env.env, timeout=60)
    assert json.loads(p2.stdout)["next_work"]["work"] is None


def test_hook_in_process_unauthenticated_and_forbidden(env, capsys):
    e = {**env.env, "CHIEF_GATEWAY_TOKEN_SECRET": "missing.secret"}
    assert HK.main(["--family", "DEN"], env=e) == 3
    assert HK.main(["--family", "CON"], env=env.env) == 4          # chief.self of DEN may not pull CON work
    capsys.readouterr()


def test_tokens_cli_prints_token_once_and_hash_entry():
    p = subprocess.run([sys.executable, "-m", "orchestrator.chiefs.tokens", "den-chief", "DEN", "chief.self"], capture_output=True, text=True,
                       env={"PYTHONPATH": str(ROOT / "src"), "PATH": os.environ["PATH"]}, timeout=60)
    assert p.returncode == 0
    lines = p.stdout.splitlines()
    tok = lines[0].split(": ", 1)[1]
    entry = json.loads(lines[1].split(": ", 1)[1])
    assert entry["den-chief"]["family"] == "DEN" and len(entry["den-chief"]["sha256"]) == 64 and tok not in lines[1]
    bad = subprocess.run([sys.executable, "-m", "orchestrator.chiefs.tokens"], capture_output=True, text=True,
                         env={"PYTHONPATH": str(ROOT / "src"), "PATH": os.environ["PATH"]}, timeout=60)
    assert bad.returncode == 2


def test_hooks_template_and_onboarding_snippet_are_consistent():
    tpl = json.loads((ROOT / "deploy/chiefs/hooks.json.template").read_text())
    cmds = json.dumps(tpl)
    assert "orchestrator.chiefs.hook" in cmds and "--family" in cmds
    doc = (ROOT / "docs/chief-onboarding.md").read_text()
    for needle in ("register_chief", "heartbeat", "next_work", "report_progress", "complete_work", "CHIEF_GATEWAY_TOKEN_SECRET",
                   "orchestrator.chiefs.gateway", "hooks.json"):
        assert needle in doc
    assert "cio_" not in doc.replace("cio_…", "")                   # never a real token in the doc


def test_gateway_main_in_process_serves_stdio(env):
    import io
    from orchestrator.chiefs import gateway as G
    out = io.StringIO()
    rc = G.main(stdin=io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                                              "params": {"name": "register_chief", "arguments": REG}}) + "\n"), stdout=out, env=env.env)
    assert rc == 0 and json.loads(out.getvalue())["result"]["structuredContent"]["chief_id"] == "den-chief"
    out2 = io.StringIO()
    G.main(stdin=io.StringIO(json.dumps({"jsonrpc": "2.0", "id": 8, "method": "tools/list"}) + "\n"), stdout=out2,
           env={**env.env, "CHIEF_GATEWAY_TOKEN_SECRET": "", "CHIEF_GATEWAY_TOKEN": env.tok})
    assert len(json.loads(out2.getvalue())["result"]["tools"]) == 7
