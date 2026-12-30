#!/usr/bin/env bash
# Chief Arena GUI (127.0.0.1, port from config/orchestrator.yaml). nohup + pidfile, not launchd.
set -euo pipefail
cd "$(dirname "$0")/.."
PID=var/web.pid; LOG=var/web.log; mkdir -p var
alive() { [ -f "$PID" ] && kill -0 "$(cat "$PID")" 2>/dev/null; }
case "${1:-status}" in
  start) if alive; then echo "web running pid $(cat $PID)"; exit 0; fi
    PYTHONPATH=src nohup .venv/bin/python -u -m orchestrator.web </dev/null >>"$LOG" 2>&1 &
    echo $! > "$PID"; sleep 2
    alive && tail -1 "$LOG" || { echo "web failed"; tail -5 "$LOG"; exit 1; } ;;
  foreground|fg)
    echo $$ > "$PID"
    PYTHONPATH=src exec .venv/bin/python -u -m orchestrator.web ;;
  stop) alive && kill "$(cat $PID)"; rm -f "$PID"; echo stopped ;;
  status) alive && echo "running pid $(cat $PID)" || echo "not running" ;;
esac
