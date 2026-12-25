#!/usr/bin/env bash
# Provision root-owned read-only (0444) external test-integrity exceptions registry.
# Never writable by worker or chief users; missing file means zero exceptions.
set -euo pipefail

DIR="/etc/agent-host-agents"
FILE="${DIR}/test-integrity-exceptions.json"

sudo install -d -m 0755 -o root -g root "${DIR}"
if [ ! -f "${FILE}" ]; then
  printf '[]\n' | sudo tee "${FILE}" >/dev/null
fi
sudo chown root:root "${FILE}"
sudo chmod 0444 "${FILE}"

echo "Provisioned read-only test-integrity exceptions registry (${FILE}, mode 0444)"
