#!/usr/bin/env bash
# PLT-791 (UC-PLT-791): Cap Java/Gradle build memory and serialize heavy builds via POSIX flock.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -x "${ROOT}/.venv/bin/python" ]]; then
  PY="${ROOT}/.venv/bin/python"
else
  PY="$(command -v python3)"
fi

exec env PYTHONPATH="${ROOT}/src${PYTHONPATH:+:${PYTHONPATH}}" "${PY}" -m orchestrator.java_build_wrapper "$@"
