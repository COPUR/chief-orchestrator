"""TDD boot-smoke, systemd deploy-config, and static entry-point symbol tests for PLT-257 (UC-PLT-139)."""

from __future__ import annotations

import ast
import importlib
import os
import shutil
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
    assert defaults["kaneo_api_url"] == "http://127.0.0.1:5173"
    assert defaults["kaneo_api_key"] == ""
    assert defaults["intake_dir"] == str(pathlib.Path("~/grok-handover/orders/intake").expanduser())
    assert defaults["approvals_path"] == "/etc/agent-host-agents/order-approvals.json"
    assert defaults["kaneo_env_file"] == "/etc/agent-host/kaneo-linux-agent-bot.env"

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
    assert any(tok in combined.lower() for tok in ("connection refused", "failed client connect", "connecterror", "unavailable")), (
        f"Gate A worker did not positively reach Temporal connect:\n{combined}"
    )


def test_orchestrator_worker_subprocess_boot_smoke(tmp_path):
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "profiles": {"live": {}},
                "temporal": {"target": "127.0.0.1:1", "namespace": "agentops"},
                "worker": {"queue": "chief-plt"},
                "repos": [{"slug": "plt", "repo": "COPUR/chief-orchestrator", "enabled": True, "test_runner": "manifest", "features": {}}],
            }
        ),
        encoding="utf-8",
    )
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), CHIEF_CONFIG=str(cfg))
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "orchestrator.worker"],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=3,
        )
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    except subprocess.TimeoutExpired as exc:
        out_s = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err_s = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        combined = out_s + "\n" + err_s
    for bad in ("AttributeError", "ImportError", "ModuleNotFoundError", "NameError"):
        assert bad not in combined, f"orchestrator.worker boot failed with {bad}:\n{combined}"
    assert any(tok in combined.lower() for tok in ("connection refused", "failed client connect", "connecterror", "unavailable")), (
        f"orchestrator.worker did not positively reach Temporal connect:\n{combined}"
    )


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
    assert "__SERVICE_" not in text
    lines = [l.strip() for l in text.splitlines() if l.strip() and not l.strip().startswith("#")]
    assert "ExecStart=/opt/agent-host/chief-orch-runtime/.venv/bin/python /opt/agent-host/telegram_bridge/telegram_bridge.py run" in lines
    assert any(l.startswith("User=") and l != "User=root" for l in lines)
    assert any(l.startswith("Group=") and l != "Group=root" for l in lines)
    assert "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin" in lines
    assert "EnvironmentFile=/etc/agent-host/telegram.env" in lines
    assert "ProtectSystem=strict" in lines
    assert "ProtectHome=read-only" not in lines
    assert not any(l.startswith("Environment=BRIDGE_STATE_DIR=") for l in lines)
    rw_tokens = []
    for l in lines:
        if l.startswith("ReadWritePaths="):
            rw_tokens.extend(l.split("=", 1)[1].split())
    assert "%h/.config/colab-cli" in rw_tokens
    assert "%h/.local/state" in rw_tokens

    readme = (BRIDGE_UNIT.parent / "README.md").read_text(encoding="utf-8")
    assert "/opt/agent-host/chief-orch-runtime/.venv/bin/python" in readme
    assert ".local/state/agent-bridge" in readme
    assert ".config/colab-cli" in readme


def test_telegram_bridge_install_renders_service_user_home_without_percent_h_and_passes_systemd_verify(tmp_path):
    installer = BRIDGE_UNIT.parent / "install-telegram-bridge.sh"
    assert installer.is_file(), f"missing repo install/render script: {installer}"
    out_unit = tmp_path / "telegram-bridge.service"
    svc_home = str(tmp_path / "svc-home")
    proc = subprocess.run(
        [
            "bash",
            str(installer),
            "--render-only",
            "--user",
            "svcuser",
            "--group",
            "svcgroup",
            "--home",
            svc_home,
            "--output",
            str(out_unit),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"render failed: {proc.stderr}\n{proc.stdout}"
    rendered = out_unit.read_text(encoding="utf-8")
    assert "%h" not in rendered, "rendered system unit must not contain %h (expands to /root in system units)"
    lines = [l.strip() for l in rendered.splitlines() if l.strip() and not l.strip().startswith("#")]
    assert "User=svcuser" in lines
    assert "Group=svcgroup" in lines
    assert f"Environment=HOME={svc_home}" in lines
    assert f"Environment=PATH={svc_home}/.local/bin:/usr/local/bin:/usr/bin:/bin" in lines
    assert f"Environment=AGENT_STATUS_DIR={svc_home}/.local/state/agent-bridge/chiefs" in lines
    rw_tokens = []
    for l in lines:
        if l.startswith("ReadWritePaths="):
            rw_tokens.extend(l.split("=", 1)[1].split())
    assert f"{svc_home}/.local/state" in rw_tokens
    assert f"{svc_home}/.config/colab-cli" in rw_tokens

    # systemd-analyze is not installed on every CI runner; the rendered-content assertions above
    # always run, and the unit verification runs wherever systemd-analyze is available.
    if shutil.which("systemd-analyze") is not None:
        verify = subprocess.run(
            ["systemd-analyze", "verify", str(out_unit)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert verify.returncode == 0, f"systemd-analyze verify failed:\n{verify.stdout}\n{verify.stderr}"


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
