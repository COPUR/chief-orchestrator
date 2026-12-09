#!/usr/bin/env bash
# One nohup worker per ENABLED repo on its own queue chief-<slug> (from config/orchestrator.yaml). Not launchd.
# Usage: bin/workers.sh start|stop|status   (pidfiles var/worker-<slug>.pid, masked logs var/worker-<slug>.log)
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p var
slugs=$(PYTHONPATH=src .venv/bin/python -c 'from orchestrator import config as C; print(" ".join(r["slug"] for r in C.cfg()["repos"] if r["enabled"]))')
for s in $slugs; do
  PID=var/worker-$s.pid; LOG=var/worker-$s.log
  alive() { [ -f "$PID" ] && kill -0 "$(cat "$PID")" 2>/dev/null; }
  case "${1:-status}" in
    start)
      if alive; then echo "$s: running pid $(cat $PID)"; continue; fi
      g=$(~/grok-handover/tools/mac_guard.sh 2>/dev/null | tail -1 || true)
      echo "$g" | grep -q '"ok":true' || { echo "mac_guard says defer: $g"; exit 3; }
      CHIEF_QUEUE=chief-$s PYTHONPATH=src nohup .venv/bin/python -u -m orchestrator.worker </dev/null 2>&1 \
        | .venv/bin/python -u -c 'import sys;sys.path.insert(0,"src");from orchestrator.mask import mask
for l in sys.stdin: sys.stdout.write(mask(l)); sys.stdout.flush()' >>"$LOG" 2>&1 &
      sleep 3; pgrep -f "orchestrator.worker" -n > "$PID"; echo "$s: started pid $(cat $PID) on chief-$s" ;;
    stop) alive && kill "$(cat $PID)"; rm -f "$PID"; echo "$s: stopped" ;;
    status) alive && echo "$s: running pid $(cat $PID)" || echo "$s: not running" ;;
  esac
done
