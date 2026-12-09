"""Functional: the runner post-job hook empties only the job's _temp/workspace under RUNNER_WORKDIR, prunes DinD, deletes the job's
kind clusters and spools a ci_job_done event the steward can read. Real sh, fake docker/kind on PATH, tmp dirs."""
import json, os, pathlib, subprocess, sys
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
import pytest
from orchestrator.steward import sources as S

HOOK = pathlib.Path(__file__).resolve().parents[2] / "bin/runner-post-job.sh"


def stub(bin_dir, name, body):
    p = bin_dir / name; p.write_text("#!/bin/sh\n" + body); p.chmod(0o755)


@pytest.fixture
def runner(tmp_path):
    work = tmp_path / "work"; (work / "_temp/x").mkdir(parents=True); (work / "_tool/node").mkdir(parents=True)
    ws = work / "repo/repo"; (ws / "build").mkdir(parents=True); (ws / "src.txt").write_text("s")
    outside = tmp_path / "outside"; outside.mkdir(); (outside / "keep").write_text("k")
    spool = tmp_path / "spool"; spool.mkdir()
    b = tmp_path / "bin"; b.mkdir(); log = tmp_path / "calls.log"
    stub(b, "docker", f'echo "docker $*" >> {log}\n')
    stub(b, "kind", f'if [ "$1 $2" = "get clusters" ]; then echo gate-123; echo other-9; else echo "kind $*" >> {log}; fi\n')
    env = {"PATH": f"{b}:/usr/bin:/bin", "RUNNER_WORKDIR": str(work), "GITHUB_WORKSPACE": str(ws), "GITHUB_RUN_ID": "123",
           "GITHUB_REPOSITORY": "COPUR/daily-ev-news-agent", "GITHUB_SHA": "a" * 40, "GITHUB_REF": "refs/pull/31/merge",
           "GITHUB_HEAD_REF": "feature/x", "STEWARD_SPOOL_DIR": str(spool), "STEWARD_DIND": "1", "STEWARD_RUNNER_CONTAINER": "copur-runner-den",
           "GH_TOKEN": "github_pat_SHOULD_NEVER_BE_PRINTED_123456789"}
    return type("R", (), {"work": work, "ws": ws, "outside": outside, "spool": spool, "log": log, "env": env, "root": tmp_path})


def run(env):
    return subprocess.run(["sh", str(HOOK)], env=env, capture_output=True, text=True, timeout=60)


def test_hook_cleans_job_dirs_prunes_and_spools(runner):
    p = run(runner.env)
    assert p.returncode == 0, p.stderr
    assert list((runner.work / "_temp").iterdir()) == [] and list(runner.ws.iterdir()) == []
    assert (runner.work / "_tool/node").exists() and (runner.outside / "keep").exists()
    calls = runner.log.read_text()
    assert "docker image prune -af --filter until=24h" in calls and "kind delete cluster --name gate-123" in calls
    assert "other-9" not in calls
    assert "github_pat_" not in p.stdout + p.stderr
    evs, bad = S.SpoolSource(runner.spool).poll()
    assert not bad and evs[0].type == "ci_job_done" and evs[0].pr == 31 and evs[0].data["runner"] == "copur-runner-den"
    assert evs[0].data["hook_cleaned"] is True and evs[0].branch == "feature/x"


@pytest.mark.parametrize("wd", ["", "/", "/tmp"])
def test_hook_refuses_broad_or_missing_workdir(runner, wd):
    p = run({**runner.env, "RUNNER_WORKDIR": wd})
    assert p.returncode == 2 and "refuse" in p.stdout


def test_hook_refuses_workspace_outside_workdir(runner):
    p = run({**runner.env, "GITHUB_WORKSPACE": str(runner.outside)})
    assert p.returncode == 0 and "refuse: GITHUB_WORKSPACE" in p.stdout and (runner.outside / "keep").exists()


def test_hook_refuses_symlinked_workspace(runner):
    ln = runner.work / "repo/link"; ln.symlink_to(runner.outside)
    p = run({**runner.env, "GITHUB_WORKSPACE": str(ln)})
    assert "refuse" in p.stdout and (runner.outside / "keep").exists()


def test_hook_without_dind_kind_or_spool_still_cleans(runner):
    env = {**runner.env, "STEWARD_DIND": "0", "STEWARD_SPOOL_DIR": "", "PATH": "/usr/bin:/bin"}
    p = run(env)
    assert p.returncode == 0 and list(runner.ws.iterdir()) == [] and not list(runner.spool.iterdir())


def test_push_event_without_pr_spools_null_pr(runner):
    run({**runner.env, "GITHUB_REF": "refs/heads/main", "GITHUB_HEAD_REF": "", "GITHUB_REF_NAME": "main"})
    evs, _ = S.SpoolSource(runner.spool).poll()
    assert evs[0].pr is None and evs[0].branch == "main"
