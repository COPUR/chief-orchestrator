#!/bin/sh
# Manage the acceptance tests' own Temporal (separate compose project, loopback port from config). Never the live one.
# usage: bin/acc-temporal.sh up|down|restart|target|env      (mac_guard is honoured by `up`; no launchd, no OS-specific code)
set -eu
cd "$(dirname "$0")/.."
PY="${PYTHON:-.venv/bin/python}"
[ -x "$PY" ] || PY=python3
PYTHONPATH=src exec "$PY" -m orchestrator.acctemporal "$@"
