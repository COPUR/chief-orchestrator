#!/usr/bin/env bash
# Run the whole cumulative suite with REAL coverage (no omits, no pragmas) and write var/kpi.json.
set -euo pipefail
cd "$(dirname "$0")/.."
g=$(~/grok-handover/tools/mac_guard.sh 2>/dev/null | tail -1 || true)
echo "$g" | grep -q '"ok":true' || { echo "mac_guard says defer: $g"; exit 3; }
mkdir -p var
PYTHONPATH=src .venv/bin/python -m pytest tests -q -p no:cacheprovider --cov --cov-config=.coveragerc --cov-branch \
  --cov-report=json:var/coverage.json --cov-report=term --junitxml=var/junit.xml
PYTHONPATH=src .venv/bin/python -m orchestrator.kpi
