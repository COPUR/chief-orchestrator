#!/usr/bin/env bash
# Phase 1 for DEN: reconcile the den-sweep schedule with the PAT rule (paused IFF the DEN PAT keychain entry is missing;
# unpause only if the PAT is valid). Never prints the token. No launchd.
set -euo pipefail
cd "$(dirname "$0")/.."
cmd="${1:-reconcile}"
g=$(~/grok-handover/tools/mac_guard.sh 2>/dev/null | tail -1 || true)
echo "mac_guard: $g"
case "$cmd" in
  status)    PYTHONPATH=src .venv/bin/python -m orchestrator.schedule_ctl status ;;
  reconcile) echo "$g" | grep -q '"ok":true' || { echo "mac_guard says defer"; exit 3; }
             PYTHONPATH=src .venv/bin/python -m orchestrator.schedule_ctl reconcile ;;
  sweep)     echo "$g" | grep -q '"ok":true' || { echo "mac_guard says defer"; exit 3; }
             docker run --rm --network agent-squads_default temporalio/admin-tools:1.32.2 temporal --address chief-orch-temporal:7233 \
               --namespace agentops schedule trigger --schedule-id den-sweep ;;
  *) echo "usage: bin/phase1.sh status|reconcile|sweep"; exit 2 ;;
esac
