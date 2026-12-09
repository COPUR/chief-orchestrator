#!/usr/bin/env bash
# Native DEN worker (needs gh, keychain, git). Not launchd: nohup + pidfile. Logs are masked.
# PID tracking (9 Dec 2026): the pidfile holds the pid of the worker THIS script started, taken from $! of the
# backgrounded worker (process substitution keeps the worker itself as the background job). No pgrep: pgrep matched
# other agents' orchestrator.worker processes and could stop them. stop/kill act only on a pid whose command line is
# still "-m orchestrator.worker" (guards against pid reuse). Tests run it with their own WORKER_ROOT / WORKER_MODULE.
set -euo pipefail
ROOT="${WORKER_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}"
MODULE="${WORKER_MODULE:-orchestrator.worker}"
PY="$ROOT/.venv/bin/python"; [ -x "$PY" ] || PY="$(command -v python3)"
cd "$ROOT"
PID=var/worker.pid; LOG=var/worker.log; mkdir -p var
own_pid() {  # prints the pid only if the pidfile names a live process that is our worker module
  [ -f "$PID" ] || return 1
  local p; p="$(cat "$PID" 2>/dev/null || true)"
  [[ "$p" =~ ^[0-9]+$ ]] || return 1
  kill -0 "$p" 2>/dev/null || return 1
  ps -o command= -p "$p" 2>/dev/null | grep -q -- "-m $MODULE" || return 1
  echo "$p"
}
alive() { own_pid >/dev/null; }
case "${1:-status}" in
  start)
    if alive; then echo "worker running pid $(own_pid)"; exit 0; fi
    rm -f "$PID"
    if [ "${WORKER_SKIP_GUARD:-0}" != "1" ]; then
      g=$(~/grok-handover/tools/mac_guard.sh 2>/dev/null | tail -1 || true)
      echo "$g" | grep -q '"ok":true' || { echo "mac_guard says defer: $g"; exit 3; }
    fi
    # order matters: stdout -> masking process substitution FIRST, then stderr -> stdout, so nothing inherits the caller's pipe
    PYTHONPATH=src nohup "$PY" -u -m "$MODULE" </dev/null \
      > >(PYTHONPATH=src "$PY" -u -c 'import sys;sys.path.insert(0,"src");from orchestrator.mask import mask
for l in sys.stdin: sys.stdout.write(mask(l)); sys.stdout.flush()' >>"$LOG" 2>&1) 2>&1 &
    echo $! > "$PID"
    for _ in 1 2 3 4 5 6; do alive && break; sleep 0.5; done
    alive && echo "worker started pid $(own_pid)" || { echo "worker failed"; tail -20 "$LOG"; exit 1; } ;;
  stop) if p=$(own_pid); then kill "$p" && sleep 2; fi; rm -f "$PID"; echo stopped ;;
  kill) if p=$(own_pid); then kill -9 "$p"; fi; rm -f "$PID"; echo killed ;;
  status) alive && echo "running pid $(own_pid)" || echo "not running" ;;
  *) echo "usage: bin/worker.sh start|stop|kill|status" >&2; exit 2 ;;
esac
