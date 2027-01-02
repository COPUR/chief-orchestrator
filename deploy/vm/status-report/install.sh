#!/usr/bin/env bash
# Installs the deterministic 15-minute orchestrator Telegram status report (all families).
# Idempotent. Schedule: every 15 min, 07:00-23:45 TSİ. No LLM calls.
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
AGENT_USER="${AGENT_USER:-${SUDO_USER:-$(id -un)}}"
AGENT_UID="$(id -u "$AGENT_USER")"
DEST=/opt/agent-host/status-report
STATE=/var/lib/agent-host/status-report

sudo install -d -m 0755 "$DEST"
sudo install -m 0755 "$SRC/report.py" "$DEST/report.py"
sudo install -m 0755 "$SRC/install.sh" "$DEST/install.sh"
sudo install -m 0644 "$SRC/orchestrator-status-report.service" "$SRC/orchestrator-status-report.timer" "$DEST/"
sudo install -d -m 0755 -o "$AGENT_USER" -g "$AGENT_USER" "$STATE"

sed -e "s/__AGENT_UID__/$AGENT_UID/g" -e "s/^User=__AGENT_USER__\$/User=$AGENT_USER/" \
  "$SRC/orchestrator-status-report.service" | sudo tee /etc/systemd/system/orchestrator-status-report.service >/dev/null
sudo install -m 0644 "$SRC/orchestrator-status-report.timer" /etc/systemd/system/orchestrator-status-report.timer
sudo systemctl daemon-reload
sudo systemctl enable --now orchestrator-status-report.timer
systemctl list-timers --no-pager orchestrator-status-report.timer
