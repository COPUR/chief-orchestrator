#!/usr/bin/env bash
# Platform-independent runner for the orchestration services (docs/platform-independence.md). Works wherever Docker Compose runs.
#   bin/services.sh build | up [--profile P]... [--project NAME] | down [--project NAME] | ps | health
# Host paths come from the one config loader; secrets come from the HOST platform adapter (keychain on macOS, env/files on
# Linux) via `python -m orchestrator.platforms export-env`, evaluated into this process's environment only: never argv, never
# a file, never the image. mac_guard (the platform guard) is checked before builds and starts.
set -euo pipefail
cd "$(dirname "$0")/.."
PY="${CHIEF_PYTHON:-}"
[ -n "$PY" ] || for c in .venv/bin/python python3; do command -v "$c" >/dev/null 2>&1 && PY="$c" && break; done
cmd="${1:-ps}"; shift || true
profiles=(); project=""
while [ $# -gt 0 ]; do case "$1" in --profile) profiles+=("$2"); shift 2 ;; --project) project="$2"; shift 2 ;; *) echo "unknown arg $1" >&2; exit 2 ;; esac; done
eval "$(PYTHONPATH=src "$PY" -m orchestrator.platforms export-env)"
project="${project:-$CHIEF_PROJECT}"
guard() { PYTHONPATH=src "$PY" -m orchestrator.platforms guard >/dev/null || { echo "platform guard says defer: $(PYTHONPATH=src "$PY" -m orchestrator.platforms guard)"; exit 3; }; }
mkdir -p "$CHIEF_STATE_DIR/var" "$CHIEF_LOCKS_DIR"
dc() { COMPOSE_PROFILES="$(IFS=,; echo "${profiles[*]:-}")" docker compose -p "$project" -f deploy/compose.yaml "$@"; }
case "$cmd" in
  build) guard; docker build -f deploy/Dockerfile -t "$CHIEF_IMAGE" . ;;
  up)    guard; dc up -d --wait --wait-timeout 300 ;;
  down)  dc down ;;
  ps)    dc ps ;;
  health) for s in $(dc ps --services); do printf '%s ' "$s"; dc exec -T "$s" python -m orchestrator.health "$s" || true; done ;;
  *) echo "usage: bin/services.sh build|up|down|ps|health [--profile P] [--project NAME]" >&2; exit 2 ;;
esac
