"""agy_dispatch.sh: omit --effort when the model name already encodes the effort, and
recover once from a stored family conversation that agy no longer knows."""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


FAKE_AGY = """import json, os, pathlib, sys
args = sys.argv[1:]
log = pathlib.Path(os.environ["TEST_ARGV_LOG"])
with log.open("a") as fh:
    fh.write(json.dumps(args) + "\\n")
conv = args[args.index("--conversation") + 1] if "--conversation" in args else None
if conv and conv == os.environ.get("TEST_STALE_CONV"):
    print(json.dumps({"conversation_id": conv, "status": "ERROR",
                      "error": f'conversation "{conv}" not found'}))
    print(f'error: conversation "{conv}" not found', file=sys.stderr)
    sys.exit(1)
model = args[args.index("--model") + 1] if "--model" in args else ""
if "--effort" in args and model.endswith("-xhigh"):
    print(json.dumps({"status": "ERROR", "error": f'--effort is not supported for model "{model}"' }))
    sys.exit(1)
print(json.dumps({"conversation_id": "fresh-conversation", "status": "SUCCESS"}))
"""


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "home"
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    (seed / "README.md").write_text("base\n")
    git(seed, "add", ".")
    git(seed, "commit", "-qm", "base")
    upstream = tmp_path / "upstream" / "example" / "product.git"
    upstream.parent.mkdir(parents=True)
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(upstream)], check=True)
    shared = home / "agent-work" / "OPF" / "product"
    shared.parent.mkdir(parents=True)
    subprocess.run(["git", "clone", "-q", str(upstream), str(shared)], check=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(ROOT / "deploy/vm/agy_dispatch.sh", scripts / "agy_dispatch.sh")
    shutil.copy(ROOT / "deploy/vm/agy_isolated_workspace.py", scripts / "agy_isolated_workspace.py")
    fake = bindir / "agy"
    fake.write_text(f"#!{sys.executable}\n" + FAKE_AGY)
    fake.chmod(0o755)
    order = tmp_path / "order.md"
    order.write_text("ORDERS v2\nCard: OPF-1\nFamily: OPF\nRepository: example/product\nBranch: main\n")
    e = {k: v for k, v in os.environ.items() if k not in ("AGY_EFFORT", "AGY_MODEL", "CHIEF_WORK_DIR")}
    e.update({
        "HOME": str(home),
        "PATH": str(bindir) + os.pathsep + os.environ.get("PATH", ""),
        "GROK_HANDOVER": str(home / "grok-handover"),
        "TEST_ARGV_LOG": str(tmp_path / "argv.jsonl"),
        "CHIEF_ISOLATED_ROOT": str(tmp_path / "isolated"),
    })
    return {"env": e, "order": order, "script": scripts / "agy_dispatch.sh",
            "log": tmp_path / "argv.jsonl", "state": home / "grok-handover" / "state" / "agy-chiefs"}


def run(env, effort=None, model=None):
    e = dict(env["env"])
    if effort is not None:
        e["AGY_EFFORT"] = effort
    if model is not None:
        e["AGY_MODEL"] = model
    return subprocess.run(["bash", str(env["script"]), "OPF", str(env["order"])],
                          env=e, capture_output=True, text=True, timeout=60)


def calls(env):
    if not env["log"].exists():
        return []
    return [json.loads(line) for line in env["log"].read_text().splitlines() if line.strip()]


def test_effort_flag_omitted_only_when_model_name_encodes_effort(env):
    p = run(env, "xhigh", "gemini-4-neon-xhigh")
    assert p.returncode == 0, p.stderr
    argv = calls(env)[-1]
    assert "--effort" not in argv
    assert argv[argv.index("--model") + 1] == "gemini-4-neon-xhigh"


def test_effort_flag_kept_when_model_tier_differs_from_effort(env):
    p = run(env, "high", "gemini-4-neon-medium")
    assert p.returncode == 0, p.stderr
    argv = calls(env)[-1]
    assert argv[argv.index("--effort") + 1] == "high"


def test_effort_flag_kept_when_no_model_is_routed(env):
    p = run(env, "high")
    assert p.returncode == 0, p.stderr
    assert "--effort" in calls(env)[-1]


def test_missing_effort_still_fails_closed(env):
    p = run(env, None, "gemini-4-neon-xhigh")
    assert p.returncode == 2
    assert "RULE-GOV-05" in p.stderr
    assert calls(env) == []


def test_stale_family_conversation_is_dropped_and_retried_once(env):
    env["state"].mkdir(parents=True)
    (env["state"] / "OPF.conversation").write_text("stale-id")
    env["env"]["TEST_STALE_CONV"] = "stale-id"
    p = run(env, "high", "gemini-4-neon-high")
    assert p.returncode == 0, p.stderr
    seen = calls(env)
    assert len(seen) == 2
    assert "--conversation" in seen[0] and "--conversation" not in seen[1]
    assert (env["state"] / "OPF.conversation").read_text() == "fresh-conversation"


def test_other_failures_are_not_retried(env):
    p = run(env, "xhigh", "gemini-4-carbon-xhigh")
    assert p.returncode == 0
    env["env"]["TEST_STALE_CONV"] = ""
    assert len(calls(env)) == 1


def test_conversation_with_deleted_workspace_starts_fresh(env, tmp_path):
    env["state"].mkdir(parents=True)
    (env["state"] / "OPF.conversation").write_text("conv-old")
    gone = tmp_path / "isolated" / "OPF" / "run-gone" / "product"
    (env["state"] / "OPF.conversation-workspaces.json").write_text(json.dumps({"conv-old": str(gone)}))
    p = run(env, "high", "gemini-4-neon-high")
    assert p.returncode == 0, p.stderr
    seen = calls(env)
    assert len(seen) == 1
    assert "--conversation" not in seen[0]
    assert "starting a fresh conversation" in p.stderr
    assert not (env["state"] / "OPF.conversation.stale-workspace").exists()
    assert list(env["state"].glob("OPF.conversation.stale-workspace-*"))
    mapping = json.loads((env["state"] / "OPF.conversation-workspaces.json").read_text())
    assert "fresh-conversation" in mapping and pathlib.Path(mapping["fresh-conversation"]).name == "product"


def test_conversation_with_existing_workspace_is_resumed(env, tmp_path):
    env["state"].mkdir(parents=True)
    (env["state"] / "OPF.conversation").write_text("conv-live")
    live = tmp_path / "live-workspace"
    live.mkdir()
    (env["state"] / "OPF.conversation-workspaces.json").write_text(json.dumps({"conv-live": str(live)}))
    p = run(env, "high", "gemini-4-neon-high")
    assert p.returncode == 0, p.stderr
    seen = calls(env)
    assert seen[0][seen[0].index("--conversation") + 1] == "conv-live"


def test_deleted_workspace_found_from_first_dispatch_result(env, tmp_path):
    env["state"].mkdir(parents=True)
    (env["state"] / "OPF.conversation").write_text("conv-hist")
    results = env["state"].parents[1] / "var" / "agy-results"
    results.mkdir(parents=True)
    gone = tmp_path / "isolated" / "OPF" / "run-old" / "product"
    (results / "OPF-20261230-100000.json").write_text(json.dumps(
        {"family": "OPF", "conversation_id": "conv-hist", "workspace": str(gone), "status": "ok"}))
    p = run(env, "high", "gemini-4-neon-high")
    assert p.returncode == 0, p.stderr
    assert "--conversation" not in calls(env)[0]
