#!/usr/bin/env bash
# Provision orchestrator-only HMAC-SHA256 signing key for independent verification gate.
# Key is root-owned (0400) and delivered solely to the orchestrator worker via systemd LoadCredential.
set -euo pipefail

KEY_DIR="/etc/agent-host-orchestrator"
KEY_FILE="${KEY_DIR}/verification-signing.key"

sudo install -d -m 0700 -o root -g root "${KEY_DIR}"
if [ ! -f "${KEY_FILE}" ]; then
  openssl rand -hex 32 | sudo tee "${KEY_FILE}" >/dev/null
  sudo chmod 0400 "${KEY_FILE}"
  sudo chown root:root "${KEY_FILE}"
fi

echo "Provisioned verification signing key (root-only 0400) for systemd LoadCredential=verification-signing.key:${KEY_FILE}"
