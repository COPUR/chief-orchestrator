# Telegram Bridge Deploy Setup

Version-controlled systemd unit: `deploy/vm/telegram_bridge/telegram-bridge.service`.

## Runtime Requirements (Encoded Directly in Unit — No Manual Drop-Ins)
- **Interpreter (`ExecStart`)**: uses the orchestrator runtime virtual environment Python interpreter (`/opt/agent-host/chief-orch-runtime/.venv/bin/python`) with `temporalio` installed.
- **Colab CLI on `PATH`**: `Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin` includes the per-user local bin folder holding the Colab CLI executable.
- **State Directory**: preserves the existing `BRIDGE_STATE_DIR` default (`~/.local/state/agent-bridge`) so existing bridge state and approvals are kept intact.
- **Filesystem Sandboxing**: `ProtectSystem=strict` with `ReadWritePaths=%h/.local/state %h/.config/colab-cli` grants write access to both the per-user bridge state directory and the service user's Colab CLI config directory (`~/.config/colab-cli`).
- **Environment & Service User**: `EnvironmentFile=/etc/agent-host/telegram.env` (non-optional, never committed). Substitute `User=` / `Group=` with the host service user during installation if different from `agent-host`.

## Install
```bash
SERVICE_USER="${SERVICE_USER:-agent-host}"
SERVICE_GROUP="${SERVICE_GROUP:-$SERVICE_USER}"
sudo install -d -m 0755 /opt/agent-host/telegram_bridge
sudo install -m 0755 deploy/vm/telegram_bridge/telegram_bridge.py /opt/agent-host/telegram_bridge/
sudo install -m 0644 deploy/vm/telegram_bridge/telegram_colab_llm.py deploy/vm/telegram_bridge/mask.py /opt/agent-host/telegram_bridge/
sed -e "s/^User=.*/User=${SERVICE_USER}/" -e "s/^Group=.*/Group=${SERVICE_GROUP}/" \
  deploy/vm/telegram_bridge/telegram-bridge.service | sudo tee /etc/systemd/system/telegram-bridge.service >/dev/null
sudo systemctl daemon-reload
```
