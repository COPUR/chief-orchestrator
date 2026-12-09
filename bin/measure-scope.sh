#!/usr/bin/env bash
# Prints the measurement scope. 'safe' while the launchd workers serve the REAL queues (chief-den, security-cve, release):
# the Phase 0 acceptance tests (A1/A2 on chief-den; A2 kills a worker) and the canary tests must not run against live
# queues, so they wait for a maintenance window (MEASURE_FULL=1 forces 'full').
if [ "${MEASURE_FULL:-0}" = "1" ]; then echo full; exit 0; fi
if launchctl list 2>/dev/null | grep -q 'com\.copur\.chief-orch\.'; then echo safe; else echo full; fi
