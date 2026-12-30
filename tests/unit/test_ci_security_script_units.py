"""Unit tests for PLT-151: bin/ci-security.sh scans HEAD history (never suppressed) without being poisoned by unrelated branches."""
from __future__ import annotations

import os
import pathlib
import shutil
import stat
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "bin/ci-security.sh"


def _synthetic_secret() -> str:
    # Assembled at runtime so the test file contains no literal secret pattern.
    parts = ["ghp_", "A1b2C3d4", "E5f6G7h8", "I9j0K1l2", "M3n4O5p6", "Q7r8"]
    return "".join(parts)


def test_ci_security_script_enforces_all_three_tools_and_head_scope():
    text = SCRIPT.read_text()
    assert "set -euo pipefail" in text
    for tool in ("gitleaks", "osv-scanner", "trivy"):
        assert tool in text
    assert 'gitleaks git --log-opts="HEAD" --redact --no-banner .' in text
    assert '--log-opts="--all"' not in text
    for forbidden in ("--no-verify", "--exit-code 0", "|| true", "continue-on-error", ".gitleaksignore"):
        assert forbidden not in text


def test_ci_security_ignores_unrelated_branch_but_blocks_leaks_on_checked_out_head(tmp_path):
    repo = tmp_path / "repo"
    (repo / "bin").mkdir(parents=True)
    shutil.copy2(SCRIPT, repo / "bin/ci-security.sh")

    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name in ("osv-scanner", "trivy"):
        stub = stubs / name
        stub.write_text("#!/usr/bin/env bash\nexit 0\n")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)

    env = {
        **os.environ,
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }

    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True, env=env)
    (repo / "clean.txt").write_text("clean\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "commit", "-m", "clean main"], cwd=repo, check=True, capture_output=True, env=env)

    # Create an unrelated branch containing a secret leak
    subprocess.run(["git", "checkout", "-b", "unrelated-poison"], cwd=repo, check=True, capture_output=True, env=env)
    (repo / "leak.txt").write_text(f"token={_synthetic_secret()}\n")
    subprocess.run(["git", "add", "leak.txt"], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "commit", "-m", "leaked secret"], cwd=repo, check=True, capture_output=True, env=env)

    # Clean main must pass even though unrelated-poison exists in git refs
    subprocess.run(["git", "checkout", "main"], cwd=repo, check=True, capture_output=True, env=env)
    res_main = subprocess.run(["bash", "bin/ci-security.sh"], cwd=repo, capture_output=True, text=True, env=env)
    assert res_main.returncode == 0, res_main.stdout + res_main.stderr

    # Checked-out branch with a leak MUST still fail loudly (zero bypass)
    subprocess.run(["git", "checkout", "unrelated-poison"], cwd=repo, check=True, capture_output=True, env=env)
    res_poison = subprocess.run(["bash", "bin/ci-security.sh"], cwd=repo, capture_output=True, text=True, env=env)
    assert res_poison.returncode != 0
