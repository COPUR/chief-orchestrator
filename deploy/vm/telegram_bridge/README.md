# Telegram Bridge Deploy Setup

Version-controlled systemd unit: `deploy/vm/telegram_bridge/telegram-bridge.service`.

## Runtime Requirements (Encoded Directly in Unit — No Manual Drop-Ins)
- **Interpreter (`ExecStart`)**: uses the runtime virtual environment Python interpreter (`/opt/agent-host/venv/bin/python3`) with `temporalio` installed.
- **Colab CLI on `PATH`**: `Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin` includes the per-user local bin folder holding the Colab CLI executable.
- **Filesystem Sandboxing**: `ProtectSystem=strict` with `ReadWritePaths=/var/lib/telegram_bridge %h/.config/colab` grants write access to both the bridge state directory and the service user's Colab CLI configuration directory.
- **Secrets**: supplied externally via `/etc/agent-host/telegram-bridge.env` (never committed).

## Install
```bash
sudo install -d -m 0755 /opt/agent-host/telegram_bridge /var/lib/telegram_bridge
sudo install -m 0755 deploy/vm/telegram_bridge/telegram_bridge.py /opt/agent-host/telegram_bridge/
sudo install -m 0644 deploy/vm/telegram_bridge/telegram_colab_llm.py deploy/vm/telegram_bridge/mask.py /opt/agent-host/telegram_bridge/
sudo install -m 0644 deploy/vm/telegram_bridge/telegram-bridge.service /etc/systemd/system/telegram-bridge.service
sudo systemctl daemon-reload
```
