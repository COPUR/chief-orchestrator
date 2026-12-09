#!/usr/bin/env bash
# Run the WHOLE cumulative suite (Phase 0 and canary included) with REAL coverage (no omits, no pragmas) and write var/kpi.json.
# Ali, 9 Dec 2026 09:58 Dubai: measurement always runs the full suite on isolated queues; it is gated only by waiting for
# mac_guard, never by skipping tests.
# Isolated queues: CHIEF_QUEUE=chief-measure-$$ for workers started by tests, CHIEF_ACCEPTANCE_QUEUE=chief-acceptance-$$
# for the Phase 0 acceptance worker. Neither is a live queue served by the launchd workers; config refuses that.
set -euo pipefail
cd "$(dirname "$0")/.."
guard_ok() {
  local g swap
  g=$(~/grok-handover/tools/mac_guard.sh 2>/dev/null | tail -1 || true)
  echo "$g" | grep -q '"ok":true' || { echo "$g"; return 1; }
  swap=$(echo "$g" | sed -n 's/.*"swap_used_mb":\([0-9.]*\).*/\1/p')
  awk -v s="${swap:-0}" -v m="$MEASURE_SWAP_MAX_MB" 'BEGIN{exit !(s < m)}' || { echo "$g"; return 1; }
}
MEASURE_SWAP_MAX_MB=${MEASURE_SWAP_MAX_MB:-12000}
MEASURE_WAIT_S=${MEASURE_WAIT_S:-0}        # total time to keep waiting for mac_guard (0 = check once)
MEASURE_POLL_S=${MEASURE_POLL_S:-60}
waited=0
until out=$(guard_ok); do
  if [ "$waited" -ge "$MEASURE_WAIT_S" ]; then echo "mac_guard/swap gate not satisfied after ${waited}s: $out"; exit 3; fi
  echo "waiting for mac_guard (swap < ${MEASURE_SWAP_MAX_MB} MB): $out"
  sleep "$MEASURE_POLL_S"; waited=$((waited + MEASURE_POLL_S))
done
mkdir -p var
export CHIEF_QUEUE="chief-measure-$$"
export CHIEF_ACCEPTANCE_QUEUE="chief-acceptance-$$"
PYTHONPATH=src .venv/bin/python -m pytest tests -q -p no:cacheprovider --cov --cov-config=.coveragerc --cov-branch \
  --cov-report=json:var/coverage.json --cov-report=term --junitxml=var/junit.xml
PYTHONPATH=src .venv/bin/python -m orchestrator.kpi
