"""Every agy dispatch must run in an independent clone and leave shared checkouts unchanged."""
from __future__ import annotations

import ast
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]


def load_helper():
    spec = importlib.util.spec_from_file_location("agy_isolated_workspace_test", ROOT / "deploy/vm/agy_isolated_workspace.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    upstream = tmp_path / "upstream" / "example" / "product.git"
    upstream.parent.mkdir(parents=True)
    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "master")
    (seed / "README.md").write_text("base\n")
    git(seed, "add", ".")
    git(seed, "commit", "-qm", "base")
    git(seed, "checkout", "-qb", "feat/task")
    (seed / "task.txt").write_text("task\n")
    git(seed, "add", ".")
    git(seed, "commit", "-qm", "task")
    git(seed, "checkout", "-q", "master")
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(upstream)], check=True)
    shared = home / "agent-work" / "OPF" / "product"
    shared.parent.mkdir(parents=True)
    subprocess.run(["git", "clone", "-q", str(upstream), str(shared)], check=True)
    (shared / "user-change.txt").write_text("preserve me\n")

    bindir = tmp_path / "fake-bin"
    bindir.mkdir()
    record = tmp_path / "record.json"
    fake = bindir / "agy"
    fake.write_text(
        f"#!{sys.executable}\n"
        + """import json, os, pathlib, subprocess, sys
shared = os.environ["TEST_SHARED"]
mode = os.environ.get("TEST_MODE", "clean")
def run(*args):
    p = subprocess.run(list(args), capture_output=True, text=True)
    return p.returncode
data = {
    "cwd": os.getcwd(),
    "branch": subprocess.check_output(["git", "branch", "--show-current"], text=True).strip(),
    "prompt": sys.argv[2],
    "read": run("git", "-C", shared, "status", "--short"),
    "switch": run("git", "-C", shared, "checkout", "feat/task"),
    "switch2": run("git", "--git-dir=" + shared + "/.git", "reset", "--hard"),
    "work_env": os.environ.get("CHIEF_WORK_DIR"),
}
data["isolated_switch"] = run("git", "checkout", "-B", "feat/task")
if mode == "dirty":
    pathlib.Path("unfinished.txt").write_text("unfinished")
if mode == "commit":
    pathlib.Path("commit.txt").write_text("commit")
    run("git", "add", "commit.txt")
    run("git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-qm", "unpublished")
pathlib.Path(os.environ["TEST_RECORD"]).write_text(json.dumps(data))
print(json.dumps({"conversation_id": "test-conversation"}))
sys.exit(7 if mode == "fail" else 0)
"""
    )
    fake.chmod(0o755)
    order = tmp_path / "order.md"
    order.write_text("ORDERS v2\nCard: OPF-123\nFamily: OPF\nRepository: example/product\nBranch: feat/task\nEffort: high\n")
    e = {k: v for k, v in os.environ.items() if k not in ("CHIEF_WORK_DIR", "CHIEF_ISOLATED_ROOT", "AGY_MODEL", "CHIEF_REAL_GIT")}
    e.update({
        "HOME": str(home),
        "PATH": str(bindir) + os.pathsep + os.environ.get("PATH", ""),
        "GROK_HANDOVER": str(home / "grok-handover"),
        "TEST_SHARED": str(shared),
        "TEST_RECORD": str(record),
        "AGY_EFFORT": "high",
    })
    for k in list(os.environ):
        if k in ("CHIEF_WORK_DIR", "CHIEF_ISOLATED_ROOT", "CHIEF_REAL_GIT"):
            monkeypatch.delenv(k)
    monkeypatch.setenv("HOME", str(home))
    return {"home": home, "shared": shared, "env": e, "order": order, "record": record}


def dispatch(e, mode="clean"):
    env = {**e["env"], "TEST_MODE": mode}
    return subprocess.run(
        ["bash", str(ROOT / "deploy/vm/agy_dispatch.sh"), "OPF", str(e["order"])],
        env=env, capture_output=True, text=True, timeout=60,
    )


def snapshot(repo):
    return (
        git(repo, "symbolic-ref", "HEAD"),
        git(repo, "rev-parse", "HEAD"),
        git(repo, "status", "--porcelain"),
        (repo / ".git" / "logs" / "HEAD").read_text(),
    )


def test_dispatch_uses_unique_private_clones_and_blocks_shared_checkout_changes(env):
    shared = env["shared"]
    before = snapshot(shared)
    seen = []
    for _ in range(2):
        p = dispatch(env)
        assert p.returncode == 0, p.stderr
        d = json.loads(env["record"].read_text())
        work = pathlib.Path(d["cwd"])
        assert work != shared and shared.parent not in work.parents
        assert env["home"] / "agent-work" not in work.parents
        assert not work.exists()
        assert d["branch"] == "feat/task"
        assert d["work_env"] == str(work)
        assert str(work) in d["prompt"]
        assert d["read"] == 0
        assert d["switch"] == 2 and d["switch2"] == 2
        assert d["isolated_switch"] == 0
        result = json.loads(pathlib.Path(p.stdout.strip().splitlines()[-1]).read_text())
        assert result["workspace"] == str(work)
        seen.append(work)
    assert seen[0] != seen[1]
    assert snapshot(shared) == before


def test_requested_branch_can_also_be_checked_out_in_shared_repository(env):
    git(env["shared"], "checkout", "-q", "feat/task")
    before = snapshot(env["shared"])
    p = dispatch(env)
    assert p.returncode == 0, p.stderr
    assert json.loads(env["record"].read_text())["branch"] == "feat/task"
    assert snapshot(env["shared"]) == before


@pytest.mark.parametrize("mode", ["dirty", "commit"])
def test_unpublished_work_is_retained_for_next_dispatch(env, mode):
    p = dispatch(env, mode)
    assert p.returncode == 0, p.stderr
    previous = pathlib.Path(json.loads(env["record"].read_text())["cwd"])
    assert previous.is_dir()
    p = dispatch(env)
    assert p.returncode == 0, p.stderr
    d = json.loads(env["record"].read_text())
    assert d["cwd"] != str(previous)
    assert "Previous unpublished work" in d["prompt"]


def test_failed_dispatch_preserves_exit_code_and_cleans_unused_clone(env):
    p = dispatch(env, "fail")
    assert p.returncode == 7, p.stderr
    assert not pathlib.Path(json.loads(env["record"].read_text())["cwd"]).exists()


def test_guard_refuses_shared_checkout_before_agent_starts(env):
    h = load_helper()
    meta = h.prepare("OPF", str(env["order"]))
    try:
        h.guard(meta)
        d = json.loads(meta.read_text())
        d["workspace"] = str(env["shared"])
        meta.write_text(json.dumps(d))
        with pytest.raises(RuntimeError, match="outside|shared"):
            h.guard(meta)
    finally:
        shutil.rmtree(meta.parent)


def test_missing_isolation_helper_refuses_dispatch(env, tmp_path):
    script = tmp_path / "agy_dispatch.sh"
    shutil.copy(ROOT / "deploy/vm/agy_dispatch.sh", script)
    p = subprocess.run(["bash", str(script), "OPF", str(env["order"])], env=env["env"], capture_output=True, text=True, timeout=30)
    assert p.returncode == 2
    assert not env["record"].exists()


def test_shared_directory_cannot_be_configured_as_isolation_root(env):
    env["env"]["CHIEF_ISOLATED_ROOT"] = str(env["shared"] / "runs")
    p = dispatch(env)
    assert p.returncode == 2
    assert not env["record"].exists()


def test_new_branch_is_created_only_in_private_clone(env):
    before = snapshot(env["shared"])
    order = env["order"]
    order.write_text(order.read_text().replace("feat/task", "feat/new-task"))
    p = dispatch(env, "dirty")
    assert p.returncode == 0, p.stderr
    assert "feat/new-task" in json.loads(env["record"].read_text())["prompt"]
    assert "feat/new-task" not in git(env["shared"], "branch", "--list")
    assert snapshot(env["shared"]) == before


def test_order_without_repository_still_gets_private_git_workspace(env, monkeypatch):
    order = env["order"]
    order.write_text("Architecture review\nEffort: high\n")
    h = load_helper()
    meta = h.prepare("ADHOC", str(order))
    h.guard(meta)
    assert pathlib.Path(json.loads(meta.read_text())["workspace"], ".git").is_dir()
    assert h.finish(meta)


def test_intake_drafting_agent_runs_in_private_git_repository(tmp_path, monkeypatch):
    from orchestrator.intake import bridge

    real = subprocess.run
    calls = []

    def run(cmd, **kw):
        if cmd[0] == "agy":
            cwd = pathlib.Path(kw.get("cwd", ""))
            assert cwd.is_absolute() and (cwd / ".git").is_dir()
            calls.append(cwd)
            return subprocess.CompletedProcess(cmd, 0, "draft", "")
        return real(cmd, **kw)

    monkeypatch.setattr(bridge.subprocess, "run", run)
    bridge._default_agy_drafter("prompt", tmp_path / "order.md", 30, effort="high")
    assert len(calls) == 1 and not calls[0].exists()


def test_all_direct_agy_launches_specify_working_directory():
    for base in (ROOT / "src", ROOT / "deploy", ROOT / "bin"):
        for path in base.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
                launches = []
                for n in ast.walk(fn):
                    if isinstance(n, (ast.List, ast.Tuple)) and len(n.elts) > 1:
                        first, second = n.elts[:2]
                        if (
                            isinstance(first, ast.Constant) and first.value == "agy"
                            and isinstance(second, ast.Constant) and second.value in ("-p", "--print", "--prompt")
                        ):
                            launches.append(n)
                if launches:
                    subprocess_calls = [
                        n for n in ast.walk(fn)
                        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                        and n.func.attr in ("run", "Popen", "check_output", "check_call", "call")
                    ]
                    # A command builder that never launches agy is not a dispatch.
                    if not subprocess_calls:
                        continue
                    calls = [
                        n for n in ast.walk(fn)
                        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                        and n.func.attr in ("run", "Popen", "check_output", "check_call", "call")
                        and n.args and isinstance(n.args[0], ast.Name) and n.args[0].id == "cmd"
                    ]
                    assert calls and all(any(k.arg == "cwd" for k in c.keywords) for c in calls), str(path)
    script = (ROOT / "deploy/vm/agy_dispatch.sh").read_text(encoding="utf-8")
    assert '|| cd "$HOME"' not in script
    assert script.index('guard "$DISPATCH_META"') < script.index('CHIEF_FAMILY="$FAM" agy')


def test_orchestrator_bypasses_or_refuses_legacy_installed_dispatcher(monkeypatch):
    from orchestrator import vm_dispatch as v

    host = "/opt/agent-host/bin/agy_dispatch.sh"
    read_text = pathlib.Path.read_text

    def legacy_read(self, *args, **kwargs):
        if str(self) == host:
            return "#!/bin/bash\n# legacy shared dispatcher\n"
        return read_text(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", legacy_read)
    selected = v.ensure_isolated_dispatch_command([host, "OPF", "order.md"])
    assert selected == [str(ROOT / "deploy/vm/agy_dispatch.sh"), "OPF", "order.md"]

    monkeypatch.setattr(v.os, "access", lambda *a: False)
    with pytest.raises(v.VmDispatchError, match="isolated agy dispatcher"):
        v.ensure_isolated_dispatch_command([host, "OPF", "order.md"])


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("feat/task (main)", "feat/task"),
        ("feat/task (master)", "feat/task"),
        ("branch from default branch main, PR only, no merge.", ""),
        ("PR #110 branch feat/plt-226-intake; add commits", "feat/plt-226-intake"),
        ("#28 branch (fix/elms-112), follow-up commit", "fix/elms-112"),
        ("main", "main"),
    ],
)
def test_parse_existing_order_branch_formats(value, expected):
    assert load_helper().parse_branch(value) == expected
