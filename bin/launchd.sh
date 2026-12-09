#!/usr/bin/env bash
# LaunchAgents for the orchestrator's Temporal workers (one per used queue; see docs/launchd-workers.md).
#   bin/launchd.sh install|uninstall|status|restart [--only SLUG]     status --check exits 1 unless every enabled worker runs
# Idempotent; backs up a changed plist to var/launchd-backups/ before overwriting; validates with plutil -lint; uses
# `launchctl bootstrap gui/$(id -u)` + `kickstart`. Needs Ali's approval to install (given 9 Dec 2026 09:38 Dubai for THESE agents only).
set -euo pipefail
cd "$(dirname "$0")/.."
PY="${CHIEF_PYTHON:-}"
[ -n "$PY" ] || for c in .venv/bin/python "$HOME/grok-handover/chief-orchestrator/.venv/bin/python"; do [ -x "$c" ] && PY="$c" && break; done
[ -n "$PY" ] || { echo "no python venv found (set CHIEF_PYTHON)" >&2; exit 4; }
exec env PYTHONPATH=src "$PY" -m orchestrator.launchd "${@:-status}"
