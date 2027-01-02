"""LOCKED journey test for PLT-170 (mirror bootstrap via the VM setup script). Written by Engineering Lead.
The chief copies this file byte-for-byte to tests/journey/test_mirror_setup_locked_journey.py and MUST NOT change it.
Its sha256 is recorded in the order; any change fails the gate.

Contract:
- `bash deploy/vm/setup-chief-workers.sh mirrors` resolves each configured repo's mirror path exactly as the runtime
  config loader does (default var/mirrors/{slug} under the runtime root) and clones every configured repo that has no mirror.
- For tests, the script honours these environment overrides: CHIEF_CFG (config file), CHIEF_RUNTIME (runtime root),
  MIRROR_GIT_BASE (base URL used instead of https://github.com, e.g. a local directory of bare repos).
- Existing mirrors are never overwritten.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SETUP = REPO_ROOT / "deploy/vm/setup-chief-workers.sh"

REPOS = [
    ("den", "COPUR/daily-ev-news-agent"),
    ("con", "COPUR/EV_PnC_Consent_decision"),
    ("opf", "COPUR/OPF_Agentive_Platform_V4"),
    ("msf", "COPUR/MasruFi_Framework"),
    ("lend", "COPUR/enhanced-loan-management"),
    ("cbdc", "COPUR/enterprise-loan-management-system"),
    ("plt", "COPUR/n8n-mcp"),
]


def _git(*args: str, cwd: Path | None = None) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _source_repos(base: Path) -> None:
    for _slug, repo in REPOS:
        work = base / (repo.split("/")[1] + ".work")
        work.mkdir(parents=True)
        _git("init", "-q", "-b", "main", cwd=work)
        (work / "README.md").write_text(repo + "\n", encoding="utf-8")
        _git("-c", "user.email=t@example.com", "-c", "user.name=t", "add", ".", cwd=work)
        _git("-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "init", cwd=work)
        bare = base / "COPUR" / (repo.split("/")[1] + ".git")
        bare.parent.mkdir(parents=True, exist_ok=True)
        _git("clone", "-q", "--bare", str(work), str(bare))


def _is_git(path: Path) -> bool:
    return subprocess.run(["git", "-C", str(path), "rev-parse", "--git-dir"], capture_output=True).returncode == 0


def _run_setup(cfg: Path, runtime: Path, base: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ, CHIEF_CFG=str(cfg), CHIEF_RUNTIME=str(runtime), MIRROR_GIT_BASE=base.as_uri())
    cmd = ["bash", str(SETUP), "mirrors"]
    if os.geteuid() != 0:
        cmd = ["sudo", "-n", "-E", *cmd]
    return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=300)


def test_locked_setup_mirrors_clones_all_seven_repos(tmp_path: Path) -> None:
    base = tmp_path / "gitbase"
    _source_repos(base)
    runtime = tmp_path / "runtime"
    (runtime / "var" / "mirrors").mkdir(parents=True)
    (runtime / "var" / "mirrors" / "._den").write_bytes(b"\x00\x05\x16\x07")
    cfg = tmp_path / "orchestrator.vm.yaml"
    cfg.write_text(
        yaml.safe_dump({"repos": [{"slug": s, "chief": s.upper(), "repo": r, "enabled": True} for s, r in REPOS]}),
        encoding="utf-8",
    )

    proc = _run_setup(cfg, runtime, base)
    assert proc.returncode == 0, proc.stdout + proc.stderr

    mirrors = runtime / "var" / "mirrors"
    present = [s for s, _ in REPOS if (mirrors / s).is_dir() and _is_git(mirrors / s)]
    assert len(present) == 7, f"expected 7 mirror dirs, found {present}; stdout={proc.stdout} stderr={proc.stderr}"

    # idempotent: a second run keeps existing mirrors untouched
    before = {s: (mirrors / s).stat().st_mtime_ns for s, _ in REPOS}
    proc2 = _run_setup(cfg, runtime, base)
    assert proc2.returncode == 0, proc2.stdout + proc2.stderr
    after = {s: (mirrors / s).stat().st_mtime_ns for s, _ in REPOS}
    assert before == after, "existing mirrors were modified on the second run"
