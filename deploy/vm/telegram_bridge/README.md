# Telegram Bridge Deploy Setup

Version-controlled systemd unit template: `deploy/vm/telegram_bridge/telegram-bridge.service`
Installer / renderer: `deploy/vm/telegram_bridge/install-telegram-bridge.sh`

## Runtime Requirements (Encoded Directly in Unit — No Manual Drop-Ins)
- **Interpreter (`ExecStart`)**: uses the orchestrator runtime virtual environment Python interpreter (`/opt/agent-host/chief-orch-runtime/.venv/bin/python`) with `temporalio` installed.
- **Colab CLI on `PATH`**: includes the service user's per-user local bin folder (`<service_home>/.local/bin`) holding the Colab CLI executable.
- **State Directory**: preserves the existing `BRIDGE_STATE_DIR` default (`~/.local/state/agent-bridge`) so existing bridge state and approvals are kept intact.
- **Filesystem Sandboxing**: `ProtectSystem=strict` with `ReadWritePaths=<service_home>/.local/state <service_home>/.config/colab-cli` grants write access to both the per-user bridge state directory and the service user's Colab CLI config directory (`~/.config/colab-cli`).
- **System Unit `%h` Resolution**: in systemd system units, `%h` expands to root's home, not the `User=` home. `install-telegram-bridge.sh` resolves the service user's home directory and substitutes `%h` along with `User=` / `Group=` when rendering the installed unit.
- **Environment**: `EnvironmentFile=/etc/agent-host/telegram.env` (non-optional, never committed).

## Install
```bash
bash deploy/vm/telegram_bridge/install-telegram-bridge.sh --user "${SERVICE_USER}"
```

## Render-Only (Non-Root Verification)
```bash
bash deploy/vm/telegram_bridge/install-telegram-bridge.sh \
  --render-only --user svcuser --group svcgroup --home /tmp/svc-home --output /tmp/telegram-bridge.service
systemd-analyze verify /tmp/telegram-bridge.service
```
