#!/usr/bin/env bash
# Start/stop the two canary workers (v1 baseline, v2 canary that regresses its KPI on purpose). Dry run only.
set -euo pipefail
cd "$(dirname "$0")/.."; mkdir -p var
case "${1:-}" in
  up)
    g=$(~/grok-handover/tools/mac_guard.sh 2>/dev/null | tail -1 || true)
    echo "$g" | grep -q '"ok":true' || { echo "mac_guard says defer: $g"; exit 3; }
    for b in v1 v2; do
      fail=0; [ "$b" = v2 ] && fail=1
      CHIEF_BUILD_ID=$b CHIEF_CANARY_FAIL=$fail PYTHONPATH=src nohup .venv/bin/python -u -m orchestrator.canary_worker </dev/null >>var/canary-$b.log 2>&1 &
      echo $! > var/canary-$b.pid
    done
    sleep 8; echo "canary workers up" ;;
  down)
    for b in v1 v2; do [ -f var/canary-$b.pid ] && kill "$(cat var/canary-$b.pid)" 2>/dev/null || true; rm -f var/canary-$b.pid; done
    echo "canary workers down" ;;
esac
