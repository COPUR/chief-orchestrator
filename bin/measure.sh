#!/usr/bin/env bash
# Run the cumulative suite with REAL coverage (no omits, no pragmas) and write var/kpi.json.
# Never touches the real queues: tests use their own task queues; scope 'safe' (live launchd workers) skips the
# Phase 0/canary acceptance files and writes var/kpi.safe.json instead of kpi.json.
set -euo pipefail
cd "$(dirname "$0")/.."
scope=$(bin/measure-scope.sh)
swap=$(~/grok-handover/tools/mac_guard.sh 2>/dev/null | tail -1 || true)
echo "$swap" | grep -q '"ok":true' || { echo "mac_guard says defer: $swap"; exit 3; }
mkdir -p var
export CHIEF_QUEUE="chief-measure-$$"
tag=""; extra=()
if [ "$scope" = "safe" ]; then tag="safe"; extra=(--ignore=tests/acceptance/test_phase0.py --ignore=tests/acceptance/test_canary.py); fi
t=${tag:+.$tag}
PYTHONPATH=src .venv/bin/python -m pytest tests -q -p no:cacheprovider ${extra[@]+"${extra[@]}"} --cov --cov-config=.coveragerc --cov-branch \
  --cov-report=json:var/coverage$t.json --cov-report=term --junitxml=var/junit$t.xml
PYTHONPATH=src .venv/bin/python -m orchestrator.kpi $tag
