#!/usr/bin/env bash
# Worker for the nightly cve-rescan (task queue security-cve). nohup only, never launchd. Usage: bin/rescan-worker.sh start|stop|status
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p var
pidf=var/rescan-worker.pid
case "${1:-status}" in
  start) if [ -f $pidf ] && kill -0 "$(cat $pidf)" 2>/dev/null; then echo "running $(cat $pidf)"; exit 0; fi
         nohup env PYTHONPATH=src .venv/bin/python -m orchestrator.rescan_worker >> var/rescan-worker.log 2>&1 &
         echo $! > $pidf; echo "started $(cat $pidf)";;
  stop) [ -f $pidf ] && kill "$(cat $pidf)" 2>/dev/null || true; rm -f $pidf; echo stopped;;
  status) if [ -f $pidf ] && kill -0 "$(cat $pidf)" 2>/dev/null; then echo "running $(cat $pidf)"; else echo "not running"; fi;;
esac
