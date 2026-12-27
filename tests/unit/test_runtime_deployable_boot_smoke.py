"""TDD boot-smoke, systemd deploy-config, and static entry-point symbol tests for PLT-257 (UC-PLT-139)."""

from __future__ import annotations

import ast
import importlib
import os
import pathlib
import subprocess
import sys

import pytest
import yaml

from orchestrator import config as cfg_mod

ROOT = pathlib.Path(__file__).resolve().parents[2]
BRIDGE_UNIT = ROOT / "deploy" / "vm" / "telegram_bridge" / "telegram-bridge.service"
BRIDGE_SCRIPT = ROOT / "deploy" / "vm" / "telegram_bridge" / "telegram_bridge.py"


def test_gate_a_runtime_env_keys_and_defaults():
    assert hasattr(cfg_mod, "gate_a_runtime_env"), "orchestrator.config.gate_a_runtime_env must exist"
    defaults = cfg_mod.gate_a_runtime_env(env={})
    expected_keys = {
        "config_path",
        "intake_dir",
        "approvals_path",
        "kaneo_api_url",
        "kaneo_api_key",
        "kaneo_env_file",
        "credentials_dir",
    }
    assert set(defaults.keys()) == expected_keys
    assert defaults["kaneo_api_url"].startswith("http://127.0.0.1:")
    assert defaults["kaneo_api_key"] == ""

    custom = cfg_mod.gate_a_runtime_env(
        env={
            "CHIEF_CONFIG": "/tmp/c.yaml",
            "GATE_A_INTAKE_DIR": "/tmp/in",
            "GATE_A_APPROVALS_PATH": "/tmp/app.json",
            "KANEO_API_URL": "http://127.0.0.1:9999",
            "KANEO_API_KEY": "k-test",
            "KANEO_ENV_FILE": "/tmp/k.env",
            "CREDENTIALS_DIRECTORY": "/tmp/creds",
        }
    )
    assert custom["config_path"] == "/tmp/c.yaml"
    assert custom["intake_dir"] == "/tmp/in"
    assert custom["approvals_path"] == "/tmp/app.json"
    assert custom["kaneo_api_url"] == "http://127.0.0.1:9999"
    assert custom["kaneo_api_key"] == "k-test"
    assert custom["kaneo_env_file"] == "/tmp/k.env"
    assert custom["credentials_dir"] == "/tmp/creds"


def test_gate_a_worker_subprocess_boot_smoke(tmp_path):
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "temporal": {"target": "127.0.0.1:1", "namespace": "agentops"},
                "kaneo": {"expected_owners": {"proj-plt-1": {"project": "PLT"}}},
            }
        ),
        encoding="utf-8",
    )
    intake = tmp_path / "intake"
    intake.mkdir()
    approvals = tmp_path / "approvals.json"
    approvals.write_text("{}", encoding="utf-8")

    env = dict(
        os.environ,
        PYTHONPATH=str(ROOT / "src"),
        CHIEF_CONFIG=str(cfg),
        GATE_A_INTAKE_DIR=str(intake),
        GATE_A_APPROVALS_PATH=str(approvals),
        ORCHESTRATOR_STATE_DIR=str(tmp_path / "state"),
    )
    proc = subprocess.run(
        [sys.executable, "-m", "orchestrator.gate_a_worker"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    for bad in ("AttributeError", "ImportError", "ModuleNotFoundError", "NameError"):
        assert bad not in combined, f"Gate A worker boot failed with {bad}:\n{combined}"


def test_telegram_bridge_subprocess_dry_run_boot_smoke(tmp_path):
    state_dir = tmp_path / "state"
    colab_cfg = tmp_path / "colab_cfg"
    state_dir.mkdir()
    colab_cfg.mkdir()

    env = dict(
        os.environ,
        BRIDGE_DRY_RUN="1",
        TELEGRAM_BOT_TOKEN="000000:dry-run-synthetic",
        TELEGRAM_ALLOWED_CHAT_ID="123456",
        BRIDGE_STATE_DIR=str(state_dir),
        XDG_CONFIG_HOME=str(colab_cfg),
    )
    proc = subprocess.run(
        [sys.executable, str(BRIDGE_SCRIPT), "run"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    assert proc.returncode == 0, f"Telegram bridge dry-run failed (rc={proc.returncode}):\n{combined}"
    for bad in ("AttributeError", "ImportError", "ModuleNotFoundError", "NameError", "Traceback"):
        assert bad not in combined


def test_telegram_bridge_systemd_unit_encodes_interpreter_path_and_readwritepaths():
    assert BRIDGE_UNIT.is_file(), f"missing repository systemd unit: {BRIDGE_UNIT}"
    text = BRIDGE_UNIT.read_text(encoding="utf-8")
    assert "ExecStart=" in text
    assert "venv" in text or "python" in text
    assert "telegram_bridge.py" in text
    assert ".local/bin" in text
    assert "ProtectSystem=strict" in text
    assert "ReadWritePaths=" in text
    rw_lines = [l for l in text.splitlines() if l.strip().startswith("ReadWritePaths=")]
    rw_joined = " ".join(rw_lines)
    assert ".config/colab" in rw_joined
    assert "state" in rw_joined or "telegram_bridge" in rw_joined


def test_static_entrypoint_orchestrator_symbols_exist():
    """Verify every attribute referenced on orchestrator._cfg_mod / orchestrator.config exists on the real module."""
    targets = [
        ROOT / "src" / "orchestrator" / "gate_a_worker.py",
        ROOT / "src" / "orchestrator" / "worker.py",
    ]
    missing: list[str] = []
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        aliases: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in ("orchestrator", None):
                for alias in node.names:
                    if alias.name == "config":
                        aliases[alias.asname or alias.name] = "orchestrator.config"
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                mod_name = aliases.get(node.value.id)
                if mod_name:
                    mod = importlib.import_module(mod_name)
                    if not hasattr(mod, node.attr):
                        missing.append(f"{path.name}: {mod_name}.{node.attr}")
    assert not missing, f"Undefined orchestrator symbols referenced by entry points: {missing}"
