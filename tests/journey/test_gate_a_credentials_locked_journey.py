"""LOCKED journey test #5 for PLT-169 (Gate A credential fallback and redacted tracebacks). Written by Engineering Lead.
The chief copies this file byte-for-byte to tests/journey/test_gate_a_credentials_locked_journey.py and MUST NOT change it.
Its sha256 is recorded in the order; any change fails the gate. Locked tests 1-4 stay unchanged and must pass.

(a) When the configured key file exists but cannot be read (permission denied), the key must be loaded from the
    systemd credential: CREDENTIALS_DIRECTORY/kaneo_bot_env. An unreadable candidate must be skipped, not raise.
(b) Tracebacks and exception text written by the gate-a worker process (stderr / journal) must be redacted:
    no home dirs, no absolute paths, no owner name. The test starts the real entry point with a config path that
    does not exist, so the process fails at startup and prints the exception.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CRED_KEY = "credential-key-locked"


def test_locked_gate_a_key_falls_back_to_systemd_credential(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("permission bits are not enforced for root")
    from orchestrator import gate_a_worker as gw

    unreadable = tmp_path / "kaneo-bot.env"
    unreadable.write_text("KANEO_API_KEY=file-key\n", encoding="utf-8")
    unreadable.chmod(0o000)
    cred = tmp_path / "credentials"
    cred.mkdir()
    (cred / "kaneo_bot_env").write_text("KANEO_BASE_URL=http://127.0.0.1\nKANEO_API_KEY=" + CRED_KEY + "\n", encoding="utf-8")
    env = {
        "kaneo_api_key": "",
        "kaneo_env_file": str(unreadable),
        "credentials_dir": str(cred),
    }
    try:
        got = gw._load_kaneo_api_key(env)
    finally:
        unreadable.chmod(0o600)
    assert got == CRED_KEY, "key was not loaded from the systemd credential when the key file was unreadable"


def test_locked_gate_a_startup_traceback_is_redacted(tmp_path: Path) -> None:
    missing = tmp_path / "no-such-dir" / "orchestrator.vm.yaml"
    envp = dict(os.environ)
    envp.update({
        "PYTHONPATH": str(REPO_ROOT / "src"),
        "CHIEF_CONFIG": str(missing),
        "GATE_A_INTAKE_DIR": str(tmp_path / "intake"),
        "GATE_A_APPROVALS_PATH": str(tmp_path / "order-approvals.json"),
    })
    proc = subprocess.run([sys.executable, "-m", "orchestrator.gate_a_worker"], cwd=str(REPO_ROOT),
                          env=envp, capture_output=True, text=True, timeout=60)
    out = proc.stdout + proc.stderr
    assert proc.returncode != 0, "expected startup failure for a missing config"
    assert "Error" in out or "error" in out, "expected an exception to be reported: " + out
    home = os.path.expanduser("~")
    for needle in (str(tmp_path), home, "/home/", "/opt/", "/Users/", "site-packages/"):
        assert needle not in out, "unredacted path in worker error output: " + needle
    assert "Traceback" not in out or "[REDACTED" in out, "raw traceback printed without redaction"
    low = out.lower()
    assert "ali" + "copur" not in low and "\u00e7opur" not in low, "owner name in worker error output"
