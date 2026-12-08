#!/bin/bash
# Bring up the Temporal tier. Reads the DB password from the macOS keychain (never written to disk).
set -euo pipefail
cd "$(dirname "$0")/.."
~/grok-handover/tools/mac_guard.sh >/dev/null || { echo "mac_guard says defer"; exit 75; }
TEMPORAL_DB_PWD="$(security find-generic-password -s chief.orch.temporal-db -a temporal_orch -w)"
export TEMPORAL_DB_PWD
if [ "${1:-}" = "--setup" ]; then
  docker compose --profile setup run --rm temporal-schema 2>&1 | grep -v -i password | tail -3
fi
docker compose up -d temporal temporal-ui
if [ "${1:-}" = "--setup" ]; then docker compose --profile setup run --rm temporal-setup-ns 2>&1 | tail -15; fi
docker ps --filter name=chief-orch --format '{{.Names}} {{.Status}} {{.Ports}}'
unset TEMPORAL_DB_PWD
