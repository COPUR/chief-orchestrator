#!/usr/bin/env bash
# Restart all running orchestrator services as one recorded deployment.
# Use --lock-held only when the caller already holds /run/chief-orch-deploy.lock.
set -euo pipefail
HERE=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)
if [[ -x "$HERE/health_monitor.py" ]]; then
  MONITOR="$HERE/health_monitor.py"
else
  MONITOR="$HERE/../../../src/orchestrator/health_monitor.py"
fi
HELD=0
if [[ "$1" == "--lock-held" ]]; then HELD=1; shift; fi
if [[ $# -gt 1 || ( $# -eq 1 && "$1" != "--dry-run" ) ]]; then
  echo "usage: restart-orchestrator.sh [--lock-held] [--dry-run]" >&2
  exit 2
fi
if [[ $HELD -eq 0 ]]; then
  exec 9</run/chief-orch-deploy.lock
  flock -n 9 || { echo "another deployment holds the lock" >&2; exit 1; }
fi
mapfile -t UNITS < <(systemctl list-units --type=service --state=running --no-legend --plain 'chief-orch*' | awk '{print $1}')
if [[ "${#UNITS[@]}" -eq 0 ]]; then echo "no running orchestrator services" >&2; exit 1; fi
exec /usr/bin/python3 -I "$MONITOR" --restart-deploy "${UNITS[@]}" "$@"
