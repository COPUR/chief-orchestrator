#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_TEMPLATE="${SCRIPT_DIR}/telegram-bridge.service"
SERVICE_USER="${SERVICE_USER:-agent-host}"
SERVICE_GROUP=""
SERVICE_HOME=""
OUTPUT_PATH="/etc/systemd/system/telegram-bridge.service"
RENDER_ONLY=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --user) SERVICE_USER="$2"; shift 2 ;;
    --group) SERVICE_GROUP="$2"; shift 2 ;;
    --home) SERVICE_HOME="$2"; shift 2 ;;
    --output) OUTPUT_PATH="$2"; shift 2 ;;
    --render-only) RENDER_ONLY=1; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

SERVICE_GROUP="${SERVICE_GROUP:-${SERVICE_USER}}"
if [[ -z "${SERVICE_HOME}" ]]; then
  SERVICE_HOME="$(getent passwd "${SERVICE_USER}" | cut -d: -f6 || true)"
fi
if [[ -z "${SERVICE_HOME}" ]]; then
  echo "could not resolve home directory for user '${SERVICE_USER}'; pass --home <dir>" >&2
  exit 1
fi

render_unit() {
  sed \
    -e "s|^User=.*|User=${SERVICE_USER}|" \
    -e "s|^Group=.*|Group=${SERVICE_GROUP}|" \
    -e "s|%h|${SERVICE_HOME}|g" \
    "${UNIT_TEMPLATE}"
}

if [[ "${RENDER_ONLY}" -eq 1 ]]; then
  mkdir -p "$(dirname "${OUTPUT_PATH}")"
  render_unit > "${OUTPUT_PATH}"
  exit 0
fi

sudo install -d -m 0755 /opt/agent-host/telegram_bridge
sudo install -m 0755 "${SCRIPT_DIR}/telegram_bridge.py" /opt/agent-host/telegram_bridge/
sudo install -m 0644 "${SCRIPT_DIR}/telegram_colab_llm.py" "${SCRIPT_DIR}/mask.py" /opt/agent-host/telegram_bridge/
render_unit | sudo tee "${OUTPUT_PATH}" >/dev/null
sudo systemctl daemon-reload
