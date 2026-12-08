#!/usr/bin/env bash
# Native DEN worker (needs gh, keychain, git). Not launchd: nohup + pidfile. Logs are masked.
set -euo pipefail
cd "$(dirname "$0")/.."
PID=var/worker.pid; LOG=var/worker.log; mkdir -p var
alive() { [ -f "$PID" ] && kill -0 "$(cat "$PID")" 2>/dev/null; }
case "${1:-status}" in
  start)
    if alive; then echo "worker running pid $(cat $PID)"; exit 0; fi
    g=$(~/grok-handover/tools/mac_guard.sh 2>/dev/null | tail -1 || true)
    echo "$g" | grep -q '"ok":true' || { echo "mac_guard says defer: $g"; exit 3; }
    PYTHONPATH=src nohup .venv/bin/python -u -m orchestrator.worker </dev/null 2>&1 \
      | .venv/bin/python -u -c 'import sys;sys.path.insert(0,"src");from orchestrator.mask import mask
for l in sys.stdin: sys.stdout.write(mask(l)); sys.stdout.flush()' >>"$LOG" 2>&1 &
    sleep 3
    pgrep -f "orchestrator.worker" | head -1 > "$PID"
    alive && echo "worker started pid $(cat $PID)" || { echo "worker failed"; tail -20 "$LOG"; exit 1; } ;;
  stop) alive && kill "$(cat $PID)" && sleep 2; rm -f "$PID"; echo stopped ;;
  kill) alive && kill -9 "$(cat $PID)"; rm -f "$PID"; echo killed ;;
  status) alive && echo "running pid $(cat $PID)" || echo "not running" ;;
esac
